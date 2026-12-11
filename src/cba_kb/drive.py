"""Authenticated Drive transport. Credentials stay on this machine."""
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, Mapping, Optional, Sequence
from .common import atomic, digest
from .drive_http import build_requests_service
from .transport import record_api_call, retry_read

SCOPES = ['https://www.googleapis.com/auth/drive']
FIELDS = 'id,name,mimeType,parents,version,modifiedTime,headRevisionId,md5Checksum,sha256Checksum,size,webViewLink'
MAX_READ_WORKERS = 8
_HEX64_RE = re.compile(r'^[0-9a-f]{64}$')
_PROTECTED_POLICY_ZONES = ('current', 'history', 'staging', 'evidence')


def _parse_headless_token_info(raw_token: Any) -> Dict[str, Any]:
    """Parse headless OAuth token payload and fail closed on Service Accounts."""
    if isinstance(raw_token, Mapping):
        info: Dict[str, Any] = dict(raw_token)
    elif isinstance(raw_token, (str, bytes, bytearray)):
        text = raw_token.decode('utf-8') if isinstance(raw_token, (bytes, bytearray)) else raw_token
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError) as exc:
            raise ValueError('INVALID_DRIVE_TOKEN_JSON') from exc
        if not isinstance(parsed, dict):
            raise ValueError('INVALID_DRIVE_TOKEN_JSON')
        info = parsed
    else:
        raise ValueError('INVALID_DRIVE_TOKEN_JSON')

    cred_type = str(info.get('type') or '').strip().lower()
    client_email = str(info.get('client_email') or '').strip().lower()
    if (
        cred_type == 'service_account'
        or 'private_key' in info
        or 'private_key_id' in info
        or client_email.endswith('.gserviceaccount.com')
    ):
        raise RuntimeError(
            'SERVICE_ACCOUNT_CREDENTIALS_FORBIDDEN: personal OAuth authorized_user token required'
        )

    refresh_tok = info.get('refresh_token')
    if not isinstance(refresh_tok, str) or not refresh_tok.strip():
        raise RuntimeError(
            'DRIVE_OAUTH_REFRESH_TOKEN_MISSING: headless token JSON requires refresh_token'
        )
    return info


def credentials(root, interactive=False, credentials_store=None, *, token_json=None, environ=None):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from .oauth import authorize

    headless_source = token_json
    if headless_source is None:
        env = os.environ if environ is None else environ
        env_val = env.get('CBA_KB_DRIVE_TOKEN_JSON')
        if isinstance(env_val, str) and env_val.strip():
            headless_source = env_val

    if headless_source is not None:
        info = _parse_headless_token_info(headless_source)
        creds = Credentials.from_authorized_user_info(info, scopes=SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
        if not creds.valid or not creds.has_scopes(SCOPES):
            raise RuntimeError('Drive headless authorization invalid or missing required scopes')
        return creds

    if credentials_store is None:
        from .instance import load_instance
        credentials_store = load_instance(root).credentials_store
    directory = Path(credentials_store).resolve()
    client, token = directory/'credentials.json', directory/'token.json'
    creds = Credentials.from_authorized_user_file(str(token)) if token.exists() else None
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid or not creds.has_scopes(SCOPES):
        if not interactive:
            raise RuntimeError('Drive authorization missing from Private Instance; run make auth')
        if not client.exists():
            raise RuntimeError('Desktop OAuth client JSON missing from Private Instance credentials store')
        if 'installed' not in json.loads(client.read_text()):
            raise ValueError('Expected Desktop OAuth client (installed)')
        creds = authorize(client, SCOPES)
    directory.mkdir(parents=True,exist_ok=True)
    os.chmod(directory,0o700)
    atomic(token,creds.to_json().encode()); os.chmod(token,0o600)
    return creds


def _close_api_objects(clients):
    for api in clients:
        if api is None:
            continue
        http = getattr(api, '_http', None)
        http = getattr(http, 'http', http)
        if http is not None:
            try:
                http.close()
            except Exception:
                pass


def _assert_main_thread_writer(obj, operation):
    """Enforce 100% single-writer serial execution on the main thread."""
    main_tid = getattr(obj, '_main_thread_id', None)
    if main_tid is not None and threading.get_ident() != main_tid:
        raise RuntimeError(f'WRITE_OFF_MAIN_THREAD_FORBIDDEN:{operation}')


def _read_clients_for(obj):
    getter = getattr(obj, '_get_read_clients', None)
    if callable(getter):
        return getter()
    return getattr(obj, 'api', None), getattr(obj, 'docs', None)


def _reset_hook_for(obj):
    return getattr(obj, '_reset_read_connections', None)


def _validate_max_workers(max_workers):
    if isinstance(max_workers, bool) or not isinstance(max_workers, int) or not (1 <= max_workers <= MAX_READ_WORKERS):
        raise ValueError(f'max_workers must be an integer between 1 and {MAX_READ_WORKERS}')
    return max_workers


def map_readonly(drive, fn, items, *, max_workers=MAX_READ_WORKERS):
    """Order-preserving bounded read-only concurrency helper for Drive and fakes."""
    workers = _validate_max_workers(max_workers)
    if drive is not None and hasattr(drive, 'map_readonly'):
        return drive.map_readonly(fn, items, max_workers=workers)
    seq = list(items)
    if len(seq) <= 1 or workers == 1:
        return [fn(item) for item in seq]
    sem = threading.BoundedSemaphore(workers)

    def _run(item):
        with sem:
            return fn(item)

    with ThreadPoolExecutor(max_workers=min(workers, len(seq))) as pool:
        futures = [pool.submit(_run, item) for item in seq]
        return [fut.result() for fut in futures]


class Drive:
    def __init__(self, root, instance=None):
        self._credentials = credentials(
            root, credentials_store=instance.credentials_store if instance else None,
        )
        self._main_thread_id = threading.get_ident()
        self._read_local = threading.local()
        self._read_semaphore = threading.BoundedSemaphore(MAX_READ_WORKERS)
        self._worker_clients_lock = threading.Lock()
        self._worker_clients = []
        self.docs = None
        self._build_clients()

    def _build_readonly_client_pair(self):
        """Build an isolated (drive_api, NativeDocs) pair for a worker thread."""
        from .native import NativeDocs
        docs_api = build_requests_service('docs', 'v1', self._credentials)
        drive_api = build_requests_service('drive', 'v3', self._credentials)
        return drive_api, NativeDocs(docs_api)

    def _build_clients(self):
        """Build a fresh main-thread Drive/Docs transport pair from the same credentials."""
        from .native import NativeDocs
        docs_api = build_requests_service('docs', 'v1', self._credentials)
        self.api = build_requests_service('drive', 'v3', self._credentials)
        if self.docs is None:
            self.docs = NativeDocs(docs_api)
        else:
            self.docs.api = docs_api
        self._read_clients = (self.api, docs_api)

    def _is_worker_thread(self):
        main_tid = getattr(self, '_main_thread_id', None)
        return main_tid is not None and threading.get_ident() != main_tid

    def _get_read_clients(self):
        """Return main-thread clients on main thread, or thread-local clients on workers."""
        if not self._is_worker_thread() or getattr(self, '_credentials', None) is None:
            return getattr(self, 'api', None), getattr(self, 'docs', None)
        read_local = getattr(self, '_read_local', None)
        if read_local is None:
            return getattr(self, 'api', None), getattr(self, 'docs', None)
        pair = getattr(read_local, 'clients', None)
        if pair is None:
            pair = self._build_readonly_client_pair()
            read_local.clients = pair
            lock = getattr(self, '_worker_clients_lock', None)
            if lock is not None:
                with lock:
                    self._worker_clients.append(pair)
        return pair

    def _assert_main_thread_writer(self, operation):
        """Enforce 100% single-writer serial execution on the main thread."""
        _assert_main_thread_writer(self, operation)

    def _reset_read_connections(self):
        """Recreate fresh read transports before a read retry, never a write.

        On a worker thread, only that thread's local read client is closed and
        rebuilt so the main thread and sibling workers are never disrupted.
        """
        if self._is_worker_thread():
            read_local = getattr(self, '_read_local', None)
            pair = getattr(read_local, 'clients', None) if read_local is not None else None
            if pair is not None:
                drive_api, docs_adapter = pair
                _close_api_objects((drive_api, getattr(docs_adapter, 'api', None)))
                read_local.clients = None
            if getattr(self, '_credentials', None) is None or read_local is None:
                return
            try:
                new_pair = self._build_readonly_client_pair()
                read_local.clients = new_pair
                lock = getattr(self, '_worker_clients_lock', None)
                if lock is not None:
                    with lock:
                        self._worker_clients.append(new_pair)
            except Exception:
                pass
            return

        clients = getattr(self, '_read_clients', None) or (getattr(self, 'api', None),)
        _close_api_objects(clients)
        if getattr(self, '_credentials', None) is None:
            return
        try:
            self._build_clients()
        except Exception:
            # Keep the closed transport: the next attempt fails closed instead
            # of silently reusing a known-broken session.
            pass

    def _close_worker_read_clients(self):
        lock = getattr(self, '_worker_clients_lock', None)
        if lock is None:
            return
        with lock:
            pairs = list(self._worker_clients)
            self._worker_clients.clear()
        for drive_api, docs_adapter in pairs:
            _close_api_objects((drive_api, getattr(docs_adapter, 'api', None)))

    def map_readonly(self, fn, items, *, max_workers=MAX_READ_WORKERS):
        """Execute a read-only callable across items in bounded concurrency, preserving order."""
        workers = _validate_max_workers(max_workers)
        seq = list(items)
        if len(seq) <= 1 or workers == 1:
            return [fn(item) for item in seq]
        sem = getattr(self, '_read_semaphore', None) or threading.BoundedSemaphore(MAX_READ_WORKERS)
        local_sem = threading.BoundedSemaphore(workers) if workers < MAX_READ_WORKERS else None

        def _run(item):
            with sem:
                if local_sem is not None:
                    with local_sem:
                        return fn(item)
                return fn(item)

        try:
            with ThreadPoolExecutor(max_workers=min(workers, len(seq))) as pool:
                futures = [pool.submit(_run, item) for item in seq]
                return [fut.result() for fut in futures]
        finally:
            self._close_worker_read_clients()

    def document_json(self, file_id):
        """Raw Docs readback under the bounded read-retry policy."""
        def _call():
            _, docs = _read_clients_for(self)
            record_api_call('download_calls')
            return docs.document(file_id)
        return retry_read(_call, label='native document',
                          reset=_reset_hook_for(self))

    def get_managed_doc(self,file_id):
        if self.meta(file_id)['mimeType']!='application/vnd.google-apps.document':
            raise ValueError('Not a native Doc')
        def _call():
            _, docs = _read_clients_for(self)
            record_api_call('download_calls')
            return docs.get(file_id)
        return retry_read(_call, label='native doc',
                          reset=_reset_hook_for(self))

    def put_managed_doc(self,file_id,content):
        _assert_main_thread_writer(self, 'put_managed_doc')
        if self.meta(file_id)['mimeType']!='application/vnd.google-apps.document':
            raise ValueError('Not a native Doc')
        record_api_call('upload_calls')
        return self.docs.put(file_id,content)

    def index_cba_keys(self, parent):
        """List all pages once; reject ambiguous identities before any writes."""
        index = {}
        for item in self.list(parent):
            key = item.get('appProperties', {}).get('cba_key')
            if key is None:
                continue
            if key in index:
                raise RuntimeError('Duplicate release object key')
            index[key] = item
        return index

    def ensure_copy(self,parent,key,file_id,name,*,index=None):
        _assert_main_thread_writer(self, 'ensure_copy')
        index = self.index_cba_keys(parent) if index is None else index
        source_mime = self.meta(file_id)['mimeType']
        if key in index:
            existing = index[key]
            if existing['mimeType'] != source_mime or parent not in existing.get('parents', []):
                raise RuntimeError('Existing backup copy MIME/parent mismatch')
            return existing['id']
        record_api_call('copy_calls')
        result = self.api.files().copy(fileId=file_id,body={'name':name,'parents':[parent],
            'appProperties':{'cba_key':key}},fields='id',supportsAllDrives=True).execute(num_retries=0)['id']
        index[key] = {'id': result, 'mimeType': source_mime, 'parents': [parent],
                      'appProperties': {'cba_key': key}}
        return result

    def meta(self, file_id):
        def _call():
            api, _ = _read_clients_for(self)
            record_api_call('meta_calls')
            return api.files().get(fileId=file_id,fields=FIELDS,
                supportsAllDrives=True).execute(num_retries=0)
        return retry_read(_call, label='meta',
            reset=_reset_hook_for(self))

    def get(self, file_id):
        meta = self.meta(file_id)
        if meta['mimeType'].startswith('application/vnd.google-apps.'):
            raise ValueError('Native object requires native adapter; raw download rejected')
        return self._download(file_id)

    def get_with_meta(self, file_id, *, known_meta=None):
        """Download binary bytes once, reusing known_meta & server sha256Checksum when valid."""
        before = known_meta if known_meta is not None else self.meta(file_id)
        if before['mimeType'].startswith('application/vnd.google-apps.'):
            raise ValueError('Native object requires native adapter; raw download rejected')
        data = self._download(file_id)
        server_sha = before.get('sha256Checksum')
        if isinstance(server_sha, str) and _HEX64_RE.fullmatch(server_sha.lower()):
            if digest(data) != server_sha.lower():
                raise RuntimeError('Remote changed during download')
            return data, before
        after = self.meta(file_id)
        fp_keys = ('id', 'version', 'modifiedTime', 'mimeType', 'parents')
        if {k: before.get(k) for k in fp_keys} != {k: after.get(k) for k in fp_keys}:
            raise RuntimeError('Remote changed during download')
        return data, after

    def get_bounded(self, file_id, max_bytes):
        """Download with a hard byte bound enforced during transfer.

        Reads in chunks and aborts as soon as a completed chunk pushes the
        accumulated bytes over ``max_bytes`` (raising
        ``DownloadTooLargeError``), so a lying or missing ``size`` in
        metadata can never cause unbounded buffering. The declared size is
        used only as an early-reject optimization, never as the safety
        proof. Transient chunk failures are retried under the standard
        read-retry policy; the bound is enforced on every attempt.

        Residual: the bound is checked after each chunk lands, so the
        in-memory buffer may transiently hold up to ``max_bytes`` plus one
        chunk (chunksize) before the abort fires. Over-limit bytes are never
        checksummed, verified, or returned as success.
        """
        from .transport import DownloadTooLargeError
        if max_bytes <= 0:
            raise ValueError('max_bytes must be positive')
        meta = self.meta(file_id)
        if meta['mimeType'].startswith('application/vnd.google-apps.'):
            raise ValueError('Native object requires native adapter; raw download rejected')
        try:
            declared = int(meta.get('size') or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > max_bytes:
            raise DownloadTooLargeError(
                f'declared size {declared} exceeds max_bytes={max_bytes}')
        from googleapiclient.http import MediaIoBaseDownload
        def bounded():
            # Fresh buffer + downloader per attempt: a retry after a
            # transport reset must not reuse a downloader bound to the
            # closed session (same structure as _download).
            api, _ = _read_clients_for(self)
            record_api_call('download_calls')
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(
                buf, api.files().get_media(fileId=file_id,
                                           supportsAllDrives=True),
                chunksize=min(1024 * 1024, max_bytes))
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=0)
                if buf.tell() > max_bytes:
                    raise DownloadTooLargeError(
                        f'download exceeded max_bytes={max_bytes}')
            return buf.getvalue()
        data = retry_read(bounded, label='bounded download',
                          reset=_reset_hook_for(self))
        if len(data) > max_bytes:
            # Defense in depth: the transport must never return more than asked.
            raise DownloadTooLargeError(
                f'download returned {len(data)} bytes over max_bytes={max_bytes}')
        return data

    def _download(self, file_id):
        """Raw content read after MIME has been checked by get or the live index."""
        from googleapiclient.http import MediaIoBaseDownload
        def download():
            api, _ = _read_clients_for(self)
            record_api_call('download_calls')
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf,api.files().get_media(fileId=file_id,supportsAllDrives=True))
            done = False
            while not done:
                _, done = downloader.next_chunk(num_retries=0)
            return buf.getvalue()
        return retry_read(download, label='download', reset=_reset_hook_for(self))

    def put(self, file_id, content, mime):
        _assert_main_thread_writer(self, 'put')
        from googleapiclient.http import MediaIoBaseUpload
        actual = self.meta(file_id)['mimeType']
        if actual != mime or actual.startswith('application/vnd.google-apps.'):
            raise ValueError('MIME mismatch/native byte update rejected')
        record_api_call('upload_calls')
        return self.api.files().update(fileId=file_id,media_body=MediaIoBaseUpload(io.BytesIO(content),mimetype=mime),
                                      fields=FIELDS,supportsAllDrives=True).execute(num_retries=0)

    def move(self,file_id,destination,previous):
        _assert_main_thread_writer(self, 'move')
        record_api_call('move_calls')
        return self.api.files().update(fileId=file_id,addParents=destination,removeParents=previous,
            fields=FIELDS,supportsAllDrives=True).execute(num_retries=0)

    def rename(self, file_id, name):
        """Rename a Drive file in place (single-attempt main-thread write)."""
        _assert_main_thread_writer(self, 'rename')
        if not isinstance(file_id, str) or not file_id.strip():
            raise ValueError('INVALID_DRIVE_FILE_ID')
        if (
            not isinstance(name, str)
            or not name.strip()
            or '/' in name
            or '\\' in name
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
        ):
            raise ValueError('INVALID_DRIVE_FILENAME')
        return self.api.files().update(
            fileId=file_id,
            body={'name': name},
            fields=FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=0)

    def trash(self, file_id):
        """Move a Drive file or folder to Trash (trashed=True, never delete)."""
        _assert_main_thread_writer(self, 'trash')
        return self.api.files().update(
            fileId=file_id,
            body={'trashed': True},
            fields=FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=0)

    def list(self, parent):
        items, page = [], None
        while True:
            def _page(token=page):
                api, _ = _read_clients_for(self)
                record_api_call('list_calls')
                return api.files().list(
                    q=f"'{parent}' in parents and trashed=false",pageToken=token,
                    pageSize=1000,fields=f'nextPageToken,files({FIELDS},appProperties)',supportsAllDrives=True,
                    includeItemsFromAllDrives=True).execute(num_retries=0)
            result = retry_read(_page, label='list',
                reset=_reset_hook_for(self))
            items.extend(result.get('files',[])); page=result.get('nextPageToken')
            if not page: return items

    def ensure(self, parent, key, name, mime, content=None, *, index=None):
        _assert_main_thread_writer(self, 'ensure')
        # Recovery after a successful create with a lost response: same key, no blind duplicate.
        index = self.index_cba_keys(parent) if index is None else index
        if key in index:
            result=index[key]
            if result['mimeType']!=mime or parent not in result.get('parents', []):
                raise ValueError('Existing object MIME/parent mismatch')
            if content is not None:
                if mime.startswith('application/vnd.google-apps.'):
                    raise ValueError('Native object requires native adapter; raw download rejected')
                if digest(self._download(result['id']))!=digest(content):
                    raise RuntimeError('Immutable release object differs')
            return result['id']
        from googleapiclient.http import MediaIoBaseUpload
        body={'name':name,'parents':[parent],'mimeType':mime,'appProperties':{'cba_key':key}}
        kwargs={'body':body,'fields':'id','supportsAllDrives':True}
        if content is not None: kwargs['media_body']=MediaIoBaseUpload(io.BytesIO(content),mimetype=mime)
        record_api_call('upload_calls')
        result = self.api.files().create(**kwargs).execute(num_retries=0)['id']
        index[key] = {'id': result, 'mimeType': mime, 'parents': [parent],
                      'appProperties': {'cba_key': key}}
        return result

    def create_binary(self, parent, name, content, mime):
        _assert_main_thread_writer(self, 'create_binary')
        from googleapiclient.http import MediaIoBaseUpload
        body = {'name': name, 'parents': [parent], 'mimeType': mime}
        record_api_call('upload_calls')
        return self.api.files().create(
            body=body,
            media_body=MediaIoBaseUpload(io.BytesIO(content), mimetype=mime),
            fields=FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=0)

    def get_parents(self, file_id):
        """Return parent folder IDs for a Drive file or folder."""
        meta = self.meta(file_id)
        if not isinstance(meta, Mapping):
            raise RuntimeError(f'DRIVE_PARENTS_UNAVAILABLE:{file_id}')
        parents = meta.get('parents')
        if parents is None:
            return []
        if not isinstance(parents, list):
            raise RuntimeError(f'DRIVE_PARENTS_INVALID:{file_id}')
        return [str(p).strip() for p in parents if isinstance(p, str) and p.strip()]


_MAX_ANCESTOR_WALK_DEPTH = 64


def _normalize_parent_ids(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        val = raw.strip()
        return [val] if val else []
    if isinstance(raw, (list, tuple, set)):
        return [str(item).strip() for item in raw if isinstance(item, str) and item.strip()]
    raise ValueError('DRIVE_PARENTS_INVALID')


def _resolve_folder_parents(drive: Any, folder_id: str) -> list[str]:
    """Resolve direct parent folder IDs for real Drive or fake Drive instances.

    For real Drive (or objects exposing ``_svc``/``api``/``get_parents``/``get_file_metadata``/``meta``),
    any lookup failure fails closed with ``SNOWBALL_FOLDER_IN_PROTECTED_ZONE``.
    For minimal in-memory fakes that do not track folder hierarchy, returns ``[]``.
    """
    get_parents_fn = getattr(drive, 'get_parents', None)
    if callable(get_parents_fn):
        try:
            return _normalize_parent_ids(get_parents_fn(folder_id))
        except Exception as exc:
            raise ValueError(
                f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor_lookup_failed:{folder_id}'
            ) from exc

    get_meta_fn = getattr(drive, 'get_file_metadata', None)
    if callable(get_meta_fn):
        try:
            meta = get_meta_fn(folder_id)
            return _normalize_parent_ids(meta.get('parents') if isinstance(meta, Mapping) else None)
        except Exception as exc:
            raise ValueError(
                f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor_lookup_failed:{folder_id}'
            ) from exc

    meta_fn = getattr(drive, 'meta', None)
    if callable(meta_fn):
        try:
            meta = meta_fn(folder_id)
            return _normalize_parent_ids(meta.get('parents') if isinstance(meta, Mapping) else None)
        except Exception as exc:
            raise ValueError(
                f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor_lookup_failed:{folder_id}'
            ) from exc

    for mapping_attr in ('folder_parents', 'parents_by_id'):
        mapping = getattr(drive, mapping_attr, None)
        if isinstance(mapping, Mapping):
            return _normalize_parent_ids(mapping.get(folder_id))

    svc = getattr(drive, '_svc', None) or getattr(drive, 'api', None)
    if svc is not None or isinstance(drive, Drive):
        if svc is None:
            raise ValueError(
                f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor_lookup_unavailable:{folder_id}'
            )
        try:
            resp = svc.files().get(
                fileId=folder_id,
                fields='id,parents',
                supportsAllDrives=True,
            ).execute()
            return _normalize_parent_ids(resp.get('parents') if isinstance(resp, Mapping) else None)
        except Exception as exc:
            raise ValueError(
                f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor_lookup_failed:{folder_id}'
            ) from exc

    files_map = getattr(drive, 'files', None)
    if isinstance(files_map, Mapping) and folder_id in files_map:
        entry = files_map[folder_id]
        if isinstance(entry, Mapping):
            return _normalize_parent_ids(entry.get('parents'))

    return []


def _assert_folder_not_in_protected_zone(
    drive: Any,
    target_folder_id: str,
    protected_ids: set[str],
) -> None:
    if not protected_ids:
        raise ValueError(
            'SNOWBALL_PROTECTED_ZONE_UNCONFIGURED: protected zone folder IDs required before Drive write'
        )
    if target_folder_id in protected_ids:
        raise ValueError('SNOWBALL_FOLDER_IN_PROTECTED_ZONE')

    visited: set[str] = {target_folder_id}
    queue: list[tuple[str, int]] = [(target_folder_id, 0)]
    while queue:
        current_id, depth = queue.pop(0)
        if depth >= _MAX_ANCESTOR_WALK_DEPTH:
            raise ValueError('SNOWBALL_FOLDER_IN_PROTECTED_ZONE:max_ancestor_depth_exceeded')
        for parent_id in _resolve_folder_parents(drive, current_id):
            if parent_id in protected_ids:
                raise ValueError(f'SNOWBALL_FOLDER_IN_PROTECTED_ZONE:ancestor={parent_id}')
            if parent_id not in visited:
                visited.add(parent_id)
                queue.append((parent_id, depth + 1))


def _collect_protected_folder_ids(
    forbidden_folder_ids: Sequence[str] = (),
    production_policy: Optional[Mapping[str, Any]] = None,
) -> set[str]:
    protected: set[str] = set()
    for fid in forbidden_folder_ids or ():
        if isinstance(fid, str) and fid.strip():
            protected.add(fid.strip())
    if isinstance(production_policy, Mapping):
        root_id = production_policy.get('root_folder_id')
        if isinstance(root_id, str) and root_id.strip():
            protected.add(root_id.strip())
        zones = production_policy.get('zones')
        if isinstance(zones, Mapping):
            for zone_key in (*_PROTECTED_POLICY_ZONES, 'root', 'root_folder_id'):
                val = zones.get(zone_key)
                if isinstance(val, str) and val.strip():
                    protected.add(val.strip())
                elif isinstance(val, (list, tuple, set)):
                    for item in val:
                        if isinstance(item, str) and item.strip():
                            protected.add(item.strip())
    return protected


_SNOWBALL_CARD_PREFIX = '研究卡_'
_SNOWBALL_CARD_SUFFIX = '_CURRENT.md'


def _parse_snowball_card_filename(filename: str) -> Optional[tuple[str, str, str]]:
    """Parse ``研究卡_<player_name>_<middle>_<season>_CURRENT.md`` structurally.

    Uses ``rsplit('_', 2)`` so underscores inside ``<player_name>`` are preserved
    while ``<middle>`` (club/id/``unassigned``) and ``<season>`` are extracted
    exact-segment-wise without prefix collisions.
    """
    if not (
        isinstance(filename, str)
        and filename.startswith(_SNOWBALL_CARD_PREFIX)
        and filename.endswith(_SNOWBALL_CARD_SUFFIX)
    ):
        return None
    stem = filename[len(_SNOWBALL_CARD_PREFIX):-len(_SNOWBALL_CARD_SUFFIX)]
    parts = stem.rsplit('_', 2)
    if len(parts) != 3:
        return None
    player_part, middle_part, season_part = parts
    if not player_part or not middle_part or not season_part:
        return None
    return player_part, middle_part, season_part


def _match_legacy_unassigned_card(
    new_filename: str,
    existing_name: str,
    *,
    player_name: Optional[str] = None,
    season: Optional[str] = None,
) -> bool:
    """Return True iff ``existing_name`` is the exact legacy ``_unassigned_`` twin of ``new_filename``."""
    if existing_name == new_filename:
        return False

    existing_parsed = _parse_snowball_card_filename(existing_name)
    if existing_parsed is None:
        return False
    legacy_player, legacy_middle, legacy_season = existing_parsed
    if legacy_middle.lower() != 'unassigned':
        return False

    explicit_player = (
        '_'.join(player_name.strip().split())
        if isinstance(player_name, str) and player_name.strip()
        else None
    )
    explicit_season = (
        '_'.join(season.strip().split())
        if isinstance(season, str) and season.strip()
        else None
    )

    if explicit_player is not None and explicit_season is not None:
        expected_prefix = f'{_SNOWBALL_CARD_PREFIX}{explicit_player}_'
        expected_suffix = f'_{explicit_season}{_SNOWBALL_CARD_SUFFIX}'
        if not (
            new_filename.startswith(expected_prefix)
            and new_filename.endswith(expected_suffix)
            and len(new_filename) > len(expected_prefix) + len(expected_suffix)
        ):
            return False
        new_middle = new_filename[len(expected_prefix):-len(expected_suffix)]
        if not new_middle or new_middle.lower() == 'unassigned':
            return False
        target_player = explicit_player
        target_season = explicit_season
    else:
        new_parsed = _parse_snowball_card_filename(new_filename)
        if new_parsed is None:
            return False
        new_player, new_middle, new_season = new_parsed
        if new_middle.lower() == 'unassigned':
            return False
        if explicit_player is not None and new_player != explicit_player:
            return False
        if explicit_season is not None and new_season != explicit_season:
            return False
        target_player = new_player
        target_season = new_season

    return (
        legacy_player == target_player
        and legacy_season == target_season
        and existing_name.lower()
        == f'{_SNOWBALL_CARD_PREFIX}{target_player}_unassigned_{target_season}{_SNOWBALL_CARD_SUFFIX}'.lower()
    )


def _trash_drive_file(drive: Any, file_id: str) -> None:
    """Move a Drive file to Trash via trashed=True; never calls delete()."""
    trash_fn = getattr(drive, 'trash', None)
    if callable(trash_fn):
        trash_fn(file_id)
        return
    svc = getattr(drive, 'api', None) or getattr(drive, '_svc', None)
    if svc is not None:
        svc.files().update(
            fileId=file_id,
            body={'trashed': True},
            fields=FIELDS,
            supportsAllDrives=True,
        ).execute(num_retries=0)


def upsert_snowball_card_to_drive(
    drive,
    *,
    folder_id: str,
    filename: str,
    content_bytes: bytes,
    forbidden_folder_ids: Sequence[str] = (),
    production_policy: Optional[Mapping[str, Any]] = None,
    mime_type: str = 'text/markdown',
    player_name: Optional[str] = None,
    season: Optional[str] = None,
) -> Dict[str, Any]:
    """Topology-safe single-card Drive upserter for isolated snowball folder."""
    _assert_main_thread_writer(drive, 'upsert_snowball_card_to_drive')

    if not isinstance(folder_id, str) or not folder_id.strip():
        raise ValueError('SNOWBALL_FOLDER_ID_REQUIRED')
    target_folder_id = folder_id.strip()

    if (
        not isinstance(filename, str)
        or not filename.strip()
        or '/' in filename
        or '\\' in filename
    ):
        raise ValueError('SNOWBALL_FILENAME_INVALID')
    clean_filename = filename.strip()

    if not isinstance(content_bytes, (bytes, bytearray)):
        raise TypeError('SNOWBALL_CONTENT_MUST_BE_BYTES')
    payload = bytes(content_bytes)

    protected_ids = _collect_protected_folder_ids(
        forbidden_folder_ids=forbidden_folder_ids,
        production_policy=production_policy,
    )
    _assert_folder_not_in_protected_zone(drive, target_folder_id, protected_ids)

    from .current_state import clean
    clean(payload, clean_filename)

    folder_items = [
        item for item in drive.list(target_folder_id) if isinstance(item, Mapping)
    ]
    existing_matches = [
        item for item in folder_items if item.get('name') == clean_filename
    ]
    if len(existing_matches) > 1:
        raise RuntimeError(f'SNOWBALL_DUPLICATE_FILENAME:{clean_filename}')

    written_id: Optional[str] = None
    if existing_matches:
        written_id = str(existing_matches[0].get('id') or '') or None
        drive.put(existing_matches[0]['id'], payload, mime_type)
        action = 'updated'
    else:
        if hasattr(drive, 'create_binary'):
            created = drive.create_binary(target_folder_id, clean_filename, payload, mime_type)
            if isinstance(created, Mapping):
                written_id = str(created.get('id') or '') or None
        else:
            created_id = drive.ensure(
                target_folder_id,
                f'snowball/{clean_filename}',
                clean_filename,
                mime_type,
                payload,
            )
            if isinstance(created_id, str) and created_id:
                written_id = created_id
        action = 'created'

    retired_legacy_files: list[str] = []
    for item in folder_items:
        item_name = str(item.get('name') or '')
        item_id = str(item.get('id') or '').strip()
        if not item_id or item_id == written_id:
            continue
        if _match_legacy_unassigned_card(
            clean_filename,
            item_name,
            player_name=player_name,
            season=season,
        ):
            _trash_drive_file(drive, item_id)
            retired_legacy_files.append(item_name)

    return {
        'action': action,
        'filename': clean_filename,
        'sha256': digest(payload),
        'size_bytes': len(payload),
        'folder_role': 'SNOWBALL_ON_DEMAND',
        'drive_id_redacted': True,
        'retired_legacy_files': sorted(retired_legacy_files),
    }


_NON_PLAYER_ROLES = frozenset({"CHRONICLER", "JOURNALIST", "REPORTER", "MEDIA", "记者", "媒体"})
_PERS_UID_RE = re.compile(r"\bPERS-[A-Za-z0-9_-]+\b")
_MAX_SNOWBALL_CARD_BYTES = 2 * 1024 * 1024
_OWNER_META_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:person_uid|person\s+uid|subject_uid|card_owner_uid|uid|主体UID|球员UID|人物UID|唯一标识)(?:\*\*)?\s*[:：]\s*(.+)$",
    re.IGNORECASE,
)
_SEASON_META_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:season|target_season|赛季|覆盖赛季)(?:\*\*)?\s*[:：]\s*([0-9]{4}-[0-9]{4})\b",
    re.IGNORECASE,
)


def _read_drive_card_bytes(drive: Any, file_id: str) -> tuple[Optional[bytes], bool]:
    """Read card bytes via bounded Drive API (get_bounded -> get -> get_bytes). Returns (bytes, failed)."""
    get_bounded_fn = getattr(drive, 'get_bounded', None)
    get_fn = getattr(drive, 'get', None)
    get_bytes_fn = getattr(drive, 'get_bytes', None)
    if callable(get_bounded_fn):
        try:
            raw = get_bounded_fn(file_id, _MAX_SNOWBALL_CARD_BYTES)
            return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else None, False)
        except Exception:
            return (None, True)
    if callable(get_fn):
        try:
            raw = get_fn(file_id)
            return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else None, False)
        except Exception:
            return (None, True)
    if callable(get_bytes_fn):
        try:
            raw = get_bytes_fn(file_id)
            return (bytes(raw) if isinstance(raw, (bytes, bytearray)) else None, False)
        except Exception:
            return (None, True)
    return (None, False)


def _extract_card_header_metadata(text: str) -> tuple[Optional[str], bool, Optional[str]]:
    """Extract card owner PERS-* UID and verified season strictly from frontmatter, top header, or audit drawer.

    Never reads fenced code blocks, HTML comments, or ordinary body sections.
    Returns (owner_uid, has_conflict, header_season).
    """
    lines = text.splitlines()
    explicit_uids: list[str] = []
    explicit_seasons: list[str] = []

    def _collect_meta_line(line_str: str) -> None:
        m_meta = _OWNER_META_LINE_RE.match(line_str)
        if m_meta:
            for uid in _PERS_UID_RE.findall(m_meta.group(1)):
                if uid not in explicit_uids:
                    explicit_uids.append(uid)
        m_season = _SEASON_META_LINE_RE.match(line_str)
        if m_season:
            s_val = m_season.group(1)
            if s_val not in explicit_seasons:
                explicit_seasons.append(s_val)

    # 1. YAML frontmatter (if present at top of file)
    idx = 0
    if lines and lines[0].strip() == '---':
        idx = 1
        while idx < len(lines) and lines[idx].strip() != '---':
            _collect_meta_line(lines[idx])
            idx += 1
        idx += 1

    # 2. Top header block (before first ## section) & explicit audit-drawer <details> block;
    #    strictly skip fenced code blocks and HTML comments everywhere.
    in_header = True
    in_audit_drawer = False
    in_fence = False
    fence_marker = ''
    in_html_comment = False
    seen_h1 = False

    for line in lines[idx:]:
        stripped = line.strip()
        if not stripped:
            continue
        # Track HTML comments
        if in_html_comment:
            if '-->' in stripped:
                in_html_comment = False
            continue
        if stripped.startswith('<!--'):
            if '-->' not in stripped:
                in_html_comment = True
            continue
        # Track fenced code blocks (``` or ~~~)
        if in_fence:
            if stripped.startswith(fence_marker):
                in_fence = False
                fence_marker = ''
            continue
        if stripped.startswith('```') or stripped.startswith('~~~'):
            in_fence = True
            fence_marker = '```' if stripped.startswith('```') else '~~~'
            continue
        # Track renderer audit drawer
        if stripped.startswith('<details') and 'audit-drawer' in stripped:
            in_audit_drawer = True
            continue
        if in_audit_drawer and stripped.startswith('</details>'):
            in_audit_drawer = False
            continue
        # First ## heading terminates top header block
        if in_header and stripped.startswith('##'):
            in_header = False
            continue

        if in_header:
            if not seen_h1 and stripped.startswith('# '):
                seen_h1 = True
                for uid in _PERS_UID_RE.findall(stripped):
                    if uid not in explicit_uids:
                        explicit_uids.append(uid)
                continue
            _collect_meta_line(line)
        elif in_audit_drawer:
            _collect_meta_line(line)

    header_season = explicit_seasons[0] if len(explicit_seasons) == 1 else None
    if len(explicit_uids) > 1:
        return (None, True, header_season)
    if len(explicit_uids) == 1:
        return (explicit_uids[0], False, header_season)
    return (None, False, header_season)


def _extract_card_owner_uid(text: str) -> tuple[Optional[str], bool]:
    uid, conflict, _season = _extract_card_header_metadata(text)
    return (uid, conflict)


def plan_and_clean_snowball_duplicates(
    drive: Any,
    *,
    folder_id: str,
    persons: Sequence[Mapping[str, Any]] = (),
    canonical_filenames_by_uid: Optional[Mapping[str, str]] = None,
    non_player_uids: Sequence[str] = (),
    forbidden_folder_ids: Sequence[str] = (),
    production_policy: Optional[Mapping[str, Any]] = None,
    execute: bool = False,
) -> Dict[str, Any]:
    """Audit (dry-run) and optionally archive duplicate _CURRENT.md & non-player Snowball cards in Drive.

    - Dry-run (execute=False): 0 Drive writes/trashes; returns full planned_archives list.
    - Execute (execute=True): moves planned duplicates & non-player cards to Trash via _trash_drive_file
      (never calls delete() and enforces protected-zone check).
    """
    if not isinstance(folder_id, str) or not folder_id.strip():
        raise ValueError('SNOWBALL_FOLDER_ID_REQUIRED')
    target_folder_id = folder_id.strip()

    if execute:
        _assert_main_thread_writer(drive, 'plan_and_clean_snowball_duplicates')
    protected_ids = _collect_protected_folder_ids(
        forbidden_folder_ids=forbidden_folder_ids,
        production_policy=production_policy,
    )
    if protected_ids:
        _assert_folder_not_in_protected_zone(drive, target_folder_id, protected_ids)

    person_by_uid: Dict[str, Mapping[str, Any]] = {}
    uids_by_name: Dict[str, list[str]] = {}
    for p in persons or ():
        if not isinstance(p, Mapping):
            continue
        uid = str(p.get('person_uid') or '').strip()
        if not uid:
            continue
        person_by_uid[uid] = p
        for nm in (p.get('canonical_name'), *(p.get('aliases') or ())):
            s_nm = str(nm or '').strip()
            if s_nm:
                uids_by_name.setdefault(s_nm, [])
                if uid not in uids_by_name[s_nm]:
                    uids_by_name[s_nm].append(uid)

    explicit_non_players = {str(u).strip() for u in (non_player_uids or ()) if str(u).strip()}
    canonical_map = {
        str(k).strip(): str(v).strip()
        for k, v in (canonical_filenames_by_uid or {}).items()
        if str(k).strip() and str(v).strip()
    }

    def _is_non_player(uid: str) -> bool:
        if uid in explicit_non_players:
            return True
        p = person_by_uid.get(uid)
        if not p:
            return False
        primary = str(p.get('primary_role') or '').strip().upper()
        roles = {str(r).strip().upper() for r in (p.get('roles') or ()) if str(r).strip()}
        if primary:
            roles.add(primary)
        if 'PLAYER' in roles or 'COACH' in roles or 'HEAD_COACH' in roles or 'ASSISTANT_COACH' in roles:
            return False
        return bool(roles & _NON_PLAYER_ROLES)

    folder_items = [
        item for item in drive.list(target_folder_id) if isinstance(item, Mapping)
    ]

    cards_by_scope: Dict[tuple[str, str], list[Dict[str, Any]]] = {}
    planned_archives: list[Dict[str, Any]] = []
    kept_files: list[Dict[str, Any]] = []
    archived_ids: set[str] = set()

    for item in folder_items:
        item_id = str(item.get('id') or '').strip()
        item_name = str(item.get('name') or '').strip()
        if not item_id or not item_name or not item_name.endswith(_SNOWBALL_CARD_SUFFIX):
            continue
        raw_b, read_failed = _read_drive_card_bytes(drive, item_id)
        if read_failed:
            kept_files.append({
                'id': item_id,
                'name': item_name,
                'person_uid': None,
                'modifiedTime': str(item.get('modifiedTime') or ''),
                'skipped_reason': 'READ_FAILED',
            })
            continue
        resolved_uid: Optional[str] = None
        has_conflict = False
        header_season: Optional[str] = None
        if raw_b is not None:
            resolved_uid, has_conflict, header_season = _extract_card_header_metadata(
                raw_b.decode('utf-8', errors='replace')
            )
        if has_conflict:
            kept_files.append({
                'id': item_id,
                'name': item_name,
                'person_uid': None,
                'modifiedTime': str(item.get('modifiedTime') or ''),
                'skipped_reason': 'OWNER_UID_CONFLICT',
            })
            continue
        parsed_fn = _parse_snowball_card_filename(item_name)
        if not resolved_uid and parsed_fn is not None:
            cands = uids_by_name.get(parsed_fn[0]) or []
            if len(cands) == 1:
                resolved_uid = cands[0]
        elif resolved_uid and parsed_fn is not None:
            # Verify filename owner name does not conflict with another known person when unambiguous.
            fn_cands = uids_by_name.get(parsed_fn[0]) or []
            if fn_cands and resolved_uid not in fn_cands:
                kept_files.append({
                    'id': item_id,
                    'name': item_name,
                    'person_uid': None,
                    'modifiedTime': str(item.get('modifiedTime') or ''),
                    'skipped_reason': 'FILENAME_OWNER_MISMATCH',
                })
                continue

        season_conflict = bool(parsed_fn is not None and header_season and parsed_fn[2] != header_season)
        season_scope = '' if season_conflict else (parsed_fn[2] if parsed_fn is not None else (header_season or ''))
        meta = {
            'id': item_id,
            'name': item_name,
            'person_uid': resolved_uid,
            'season': season_scope,
            'modifiedTime': str(item.get('modifiedTime') or ''),
        }
        if resolved_uid and _is_non_player(resolved_uid):
            planned_archives.append({
                'id': item_id,
                'name': item_name,
                'person_uid': resolved_uid,
                'reason': 'NON_PLAYER_MISBUILT_CARD',
                'canonical_target': None,
            })
            archived_ids.add(item_id)
            continue
        if season_conflict:
            meta['skipped_reason'] = 'SEASON_SCOPE_CONFLICT'
            kept_files.append(meta)
            continue
        if resolved_uid and season_scope:
            cards_by_scope.setdefault((resolved_uid, season_scope), []).append(meta)
        else:
            if resolved_uid and not season_scope:
                meta['skipped_reason'] = 'UNKNOWN_SEASON_SCOPE'
            kept_files.append(meta)

    for (uid, _season_scope), group in sorted(cards_by_scope.items()):
        if len(group) == 1:
            kept_files.append(group[0])
            continue
        target_name = canonical_map.get(uid)
        keeper = None
        if target_name:
            for g in group:
                if g['name'] == target_name:
                    keeper = g
                    break
        if keeper is None:
            keeper = sorted(group, key=lambda g: (g['modifiedTime'], g['name']), reverse=True)[0]
        kept_files.append(keeper)
        for g in group:
            if g['id'] == keeper['id'] or g['id'] in archived_ids:
                continue
            planned_archives.append({
                'id': g['id'],
                'name': g['name'],
                'person_uid': uid,
                'reason': 'DUPLICATE_CURRENT_CARD',
                'canonical_target': keeper['name'],
            })
            archived_ids.add(g['id'])

    trashed_ids: list[str] = []
    if execute:
        for entry in planned_archives:
            _trash_drive_file(drive, entry['id'])
            trashed_ids.append(entry['id'])

    return {
        'executed': bool(execute),
        'folder_id': target_folder_id,
        'planned_archives': planned_archives,
        'kept_files': kept_files,
        'trashed_count': len(trashed_ids),
        'trashed_ids': trashed_ids,
    }
