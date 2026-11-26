"""Persistent browser upload host; content pages navigate in a same-origin frame."""
import asyncio
from contextlib import aclosing
import logging
from time import perf_counter
import json
import secrets
from urllib.parse import urlsplit

import httpx
from nicegui import app, ui
from utils.settings import get_settings
from utils.token import get_auth_header, get_user_status, token_refresh
from utils.upload_state import Upload, queues
from utils.transcription_options import language_options, transcription_options

settings = get_settings()
_tasks = set()
logger = logging.getLogger("uvicorn.error")


def owner_queue():
    storage = app.storage.user
    if '_upload_owner' not in storage:
        storage['_upload_owner'] = secrets.token_hex(24)
    return queues.setdefault(storage['_upload_owner'], [])


async def finalize_failure(upload, headers):
    """Persist failure only if the backend has not accepted the queue request."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                settings.API_URL + '/api/v1/transcriber/uploads/' + upload.id.removeprefix('upload:') + '/fail',
                headers=headers)
            response.raise_for_status()
            result = response.json()['result']
        upload.backend_id = result['uuid']
        if result['status'] in ('pending', 'in_progress', 'completed'):
            upload.phase, upload.error = 'Queued', ''
        elif result['status'] == 'failed':
            upload.phase = 'Failed'
            upload.error = upload.error or result.get('error') or 'Upload or transcription failed. Upload the file again.'
    except (httpx.HTTPError, ValueError, KeyError):
        # Keep the local failure visible and reconcile when the backend returns.
        pass


async def submit_upload(upload, headers, user_storage=None):
    """Retry transient failures with the upload identity, never as a new job."""
    started = perf_counter()
    upload.phase = 'Submitting'
    options = upload.options
    payload = dict(language=options['language'] + (' (verbatim)' if options['verbatim'] else ''),
                   speakers=options['speakers'],
                   output_format='SRT' if options['output_format'] == 'Subtitles' else 'TXT',
                   encryption_password='')
    for attempt in range(2):
        current_headers = dict(headers)
        if user_storage is not None and user_storage.get('token'):
            current_headers['Authorization'] = 'Bearer ' + user_storage['token']
        current_headers['X-Upload-Id'] = upload.id.removeprefix('upload:')
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                response = await client.put(settings.API_URL + '/api/v1/transcriber/' + upload.backend_id,
                                            headers=current_headers, json=payload)
                if response.status_code >= 500 and attempt == 0:
                    await asyncio.sleep(1)
                    continue
                response.raise_for_status()
                if response.json()['result']['status'] not in ('pending', 'in_progress', 'completed'):
                    raise ValueError('Job was not queued')
                logger.info('Upload %s: queue request %.2fs; total %.2fs', upload.id, perf_counter() - started, perf_counter() - upload.started_at)
                upload.phase = 'Queued'
                upload.error = ''
                return
        except httpx.HTTPStatusError as error:
            detail = 'Transcription could not start. Upload the file again to start a new job.'
            if error.response.status_code == 403:
                detail = 'Transcription was refused. Check your quota or sign in again, then upload the file again.'
            try:
                body = error.response.json()
                reason = body.get('detail', body.get('result', {}).get('error'))
                if isinstance(reason, dict):
                    reason = reason.get('message')
                if isinstance(reason, str) and reason.strip():
                    detail = reason
            except (ValueError, AttributeError):
                pass
            upload.error = detail
            break
        except (httpx.RequestError, ValueError, KeyError):
            if attempt == 0:
                await asyncio.sleep(1)
                continue
            upload.error = 'Could not confirm that transcription started. Checking the job status before marking it failed.'
    upload.phase = 'Failed'
    await finalize_failure(upload, current_headers)


async def forward_file(upload, file: ui.upload.FileUpload, headers, user_storage=None, *, on_failure=None):
    # Keep the NiceGUI object, not just its path: it owns its temporary file.
    # NiceGUI 3.7.1 deletes that file when the object is garbage-collected.
    started = perf_counter()
    try:
        if file.size() > settings.MAX_UPLOAD_BYTES:
            raise ValueError('File too large')
        async with aclosing(file.iterate(chunk_size=1024 * 1024)) as chunks:
            async with httpx.AsyncClient(timeout=900) as client:
                result = await client.post(settings.API_URL + '/api/v1/transcriber/stream',
                                           params={'filename': upload.filename}, headers={**headers, 'X-Upload-Id': upload.id.removeprefix('upload:')},
                                           content=chunks)
                result.raise_for_status()
                upload.backend_id = result.json()['result']['uuid']
                upload.phase = 'Uploaded'
                logger.info('Upload %s: backend transfer and encrypted storage %.2fs', upload.id, perf_counter() - started)
    except asyncio.CancelledError:
        upload.phase = 'Failed'
        upload.error = 'File transfer was interrupted. Please upload it again.'
        raise
    except httpx.HTTPStatusError as error:
        upload.phase = 'Failed'
        upload.error = 'Could not store this file. Please upload it again.'
        if error.response.status_code == 403:
            upload.error = 'Transcription was refused. Check your quota or sign in again, then upload the file again.'
            try:
                reason = error.response.json().get('result', {}).get('error')
                if isinstance(reason, str) and reason.strip():
                    upload.error = reason
            except (ValueError, AttributeError):
                pass
    except Exception:
        upload.phase = 'Failed'
        upload.error = 'Could not store this file. Please upload it again.'
    finally:
        # The iterator is closed even on cancellation. Release our ownership
        # before queueing/reconciling; NiceGUI handles temporary-file deletion.
        del file
    if upload.phase != 'Uploaded':
        await finalize_failure(upload, headers)
    elif upload.options:
        await submit_upload(upload, headers, user_storage)
    if upload.phase == 'Failed' and on_failure is not None:
        on_failure(upload)


async def can_start_browser_upload(headers):
    """Check existing quota once, before starting the browser transfer."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(settings.API_URL + '/api/v1/transcriber/upload-quota', headers=headers)
            response.raise_for_status()
            result = response.json()['result']
        if result['allowed'] is False:
            ui.notify(result['error'] or 'Transcription quota exceeded. Contact your administrator, then upload the file again.', type='negative')
            return False
        return True
    except (httpx.HTTPError, ValueError, KeyError):
        ui.notify('Unable to check your quota. Please try again.', type='negative')
        return False


async def refresh_upload_quota(label, headers):
    """Refresh available shared transcription time when the dialog opens."""
    label.set_text('')
    label.set_visibility(False)
    label.classes(remove='text-negative')
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(settings.API_URL + '/api/v1/transcriber/upload-quota', headers=headers)
            response.raise_for_status()
            remaining = response.json()['result']['remaining_seconds']
        if label.is_deleted:
            return
        if remaining is None:
            return
        hours, minutes = divmod(int(remaining) // 60, 60)
        label.set_text(f'Remaining quota: {hours}h {minutes:02d}m')
        label.set_visibility(True)
        if remaining < 5 * 3600:
            label.classes(add='text-negative')
    except (httpx.HTTPError, ValueError, KeyError):
        if not label.is_deleted:
            label.set_text('Remaining quota: Unavailable')
            label.set_visibility(True)


def show_upload_failure(upload):
    """Keep the failure readable until the user dismisses it."""
    with ui.dialog() as dialog:
        with ui.card().classes('w-full').style('max-width: 560px;'):
            ui.label('Transcription could not start').classes('text-h6')
            ui.label(upload.filename).style('overflow-wrap: anywhere;')
            ui.label(upload.error).style('white-space: pre-wrap; overflow-wrap: anywhere;')
            ui.label('After resolving the problem, upload the file again.').classes('text-sm')
            ui.button('Close', on_click=dialog.close)
    dialog.open()


def register():
    @ui.page('/workspace')
    def workspace(view: str = '/home'):
        if not token_refresh() or not get_user_status():
            ui.navigate.to('/')
            return
        from utils.common import default_styles, sanitize_filename, _default_transcription_language
        ui.add_head_html(default_styles)
        # Apply the saved colour theme to the outer shell too (None = auto/follow
        # system); without this it falls back to ui.run's default (light).
        ui.dark_mode(app.storage.user.get("dark_mode", None)).bind_value(app.storage.user, "dark_mode")
        ui.add_head_html('<style>.nicegui-content{padding:0!important} .upload-overlay{position:fixed;inset:0;z-index:5000;background:#0005;align-items:center;justify-content:center}'
                         # Uploader header coloured here rather than via Quasar color props, whose
                         # classes cannot be overridden for dark mode. Light values match grey-2/grey-9.
                         ' .upload-picker .q-uploader__header{background-color:#f5f5f5;color:#424242}'
                         ' .body--dark .upload-picker .q-uploader__header{background-color:var(--color-control-bg);color:var(--color-text-primary)}</style>')
        parsed = urlsplit(view)
        if parsed.scheme or parsed.netloc or not parsed.path.startswith('/') or parsed.path in ('/', '/workspace', '/logout'):
            view = '/home'
        client = ui.context.client
        uploads = owner_queue()
        batch = []
        user_storage = app.storage.user
        starting = False
        frame = ui.element('iframe').props('title="Speech2Text workspace"').style('width:100%;height:100vh;border:0;display:block')
        frame._props['src'] = view
        frame.props('id=workspace-content')
        with ui.column().classes('upload-overlay').props('id=upload-settings-overlay tabindex=-1') as overlay:
            with ui.card().style('width:560px;max-width:94vw;max-height:90vh;overflow-y:auto;padding:24px;gap:16px'):
                ui.label('Upload & transcription settings').classes('text-lg font-medium')
                max_size = float(settings.MAX_UPLOAD_BYTES)
                for size_unit in ('bytes', 'KiB', 'MiB', 'GiB', 'TiB'):
                    if max_size < 1024 or size_unit == 'TiB':
                        break
                    max_size /= 1024
                upload_limits = f'Choose up to 5 files, each no larger than {max_size:g} {size_unit}.'
                ui.label(upload_limits + ' Each file will be transcribed automatically after uploading.').classes('text-sm')
                quota_remaining = ui.label().classes('text-sm')
                quota_remaining.set_visibility(False)

                async def receive(event):
                    item = next((u for u in batch if not u.received and u.phase == 'Uploading' and u.filename == sanitize_filename(event.file.name)), None)
                    if item is None:
                        return
                    received_at = perf_counter()
                    logger.info('Upload %s: browser transfer and framework buffering %.2fs', item.id, received_at - item.started_at)
                    headers = dict(get_auth_header() or {})
                    item.received = True
                    item.phase = 'Uploading'
                    try:
                        if event.file.size() > settings.MAX_UPLOAD_BYTES:
                            raise ValueError('File too large')
                        # The coroutine retains the upload object after this callback
                        # returns; _tasks retains the coroutine across page navigation.
                        def report_failure(upload):
                            with client:
                                show_upload_failure(upload)
                        task = asyncio.create_task(forward_file(item, event.file, headers, user_storage,
                                                                on_failure=report_failure))
                        _tasks.add(task)
                        task.add_done_callback(_tasks.discard)
                    except Exception:
                        item.phase = 'Failed'
                        item.error = 'Could not receive this file. Check its size and try again.'
                        with client:
                            show_upload_failure(item)

                uploader = ui.upload(label='Choose files', on_upload=receive, multiple=True, auto_upload=False,
                                     max_files=5, max_file_size=settings.MAX_UPLOAD_BYTES,
                                     on_rejected=lambda: ui.notify(upload_limits + " Use a supported audio or video format.", type="warning")).classes('w-full upload-picker')
                uploader.props('flat bordered hide-upload-btn accept=.mp3,.wav,.flac,.mp4,.mkv,.avi,.m4a,.aiff,.aif,.mov,.ogg,.opus,.webm,.wma,.mpg,.mpeg')

                uploader.add_slot('header', r"""
                    <div class="row items-center full-width q-pa-sm">
                        <div class="col">
                            <div class="text-subtitle2">Choose files</div>
                            <div class="text-caption">{{ props.uploadSizeLabel }}</div>
                        </div>
                        <q-btn v-if="props.canAddFiles" flat round dense icon="add" aria-label="Choose files" @click="props.pickFiles">
                            <q-uploader-add-trigger />
                            <q-tooltip>Add files</q-tooltip>
                        </q-btn>
                    </div>
                """)
                uploader.add_slot('list', r"""
                    <q-list separator>
                        <q-item v-for="file in props.files" :key="file.__key">
                            <q-item-section style="min-width:0">
                                <q-item-label style="overflow-wrap:anywhere">{{ file.name }}</q-item-label>
                                <q-item-label caption>{{ file.__sizeLabel }}</q-item-label>
                            </q-item-section>
                            <q-item-section side>
                                <q-btn flat round dense icon="close" :aria-label="'Remove ' + file.name" @click="props.removeFile(file)">
                                    <q-tooltip>Remove file</q-tooltip>
                                </q-btn>
                            </q-item-section>
                        </q-item>
                    </q-list>
                """)

                ui.separator()
                language = ui.select(language_options(settings.WHISPER_LANGUAGES, settings.EXPERIMENTAL_LANGUAGES), label='Language',
                                     value=_default_transcription_language()).classes('w-full').props('outlined dense')
                with ui.row().classes('items-center gap-1'):
                    output_format = ui.radio(['Transcript', 'Subtitles'], value='Transcript').props('inline')
                    with ui.button(icon='info_outline').props(
                        'flat round dense size=sm aria-label="About transcript and subtitles"', remove='color'
                    ).classes('opacity-60') as format_help:
                        format_tooltip = ui.tooltip(
                            'Transcript: Text organised by speaker, for reading and editing.\n\n'
                            'Subtitles: Timed captions for displaying alongside your audio or video.'
                        ).style('max-width: min(300px, 85vw); white-space: pre-line;')
                    format_help.on('click', lambda: format_tooltip.run_method('show'))
                    format_help.on('focus', lambda: format_tooltip.run_method('show'))
                    format_help.on('blur', lambda: format_tooltip.run_method('hide'))
                with ui.expansion('More options', icon='tune').classes('w-full'):
                    speakers = ui.number('Number of speakers', value=0, min=0, step=1).classes('w-full').props('outlined dense')
                    ui.label('0 detects the number automatically.').classes('text-xs opacity-60')
                    verbatim = ui.checkbox('Verbatim — include filler words and repetitions', value=False)
                def update_verbatim():
                    supported = language.value.lower() in ('swedish', 'norwegian')
                    verbatim.set_visibility(supported)
                    if not supported:
                        verbatim.value = False
                language.on_value_change(lambda _: update_verbatim())
                update_verbatim()
                remember = ui.checkbox('Remember output type', value=False).classes('text-sm')
                remember.tooltip('Use your Transcript or Subtitles choice for future uploads. Speaker count is not saved.').style('max-width: min(320px, calc(100vw - 32px)); white-space: normal;')

                async def begin_upload():
                    nonlocal starting
                    if starting:
                        return
                    starting = True
                    start_button.disable()
                    try:
                        options = transcription_options(language.value, output_format.value,
                                                        speakers.value, verbatim.value, settings.WHISPER_LANGUAGES)
                        files = await ui.run_javascript(f"getElement({uploader.id}).$refs.qRef.files.map(f => ({{name:f.name,size:f.size}}))")
                        if not files:
                            ui.notify('Choose at least one file.', type='warning')
                            return
                        if len(files) > 5 or any(not 0 <= int(f['size']) <= settings.MAX_UPLOAD_BYTES for f in files):
                            ui.notify(upload_limits, type='warning')
                            return
                        if not await can_start_browser_upload(get_auth_header()):
                            return
                        from utils.usage import record
                        record(f"upload.batch.{len(files)}")
                        batch.clear()
                        for metadata in files:
                            item = Upload(sanitize_filename(metadata['name']), int(metadata['size']), options=dict(options))
                            batch.append(item)
                            uploads.append(item)
                        if remember.value:
                            user_storage['upload_defaults'] = {key: options[key] for key in ('output_format', 'verbatim')}
                        overlay.set_visibility(False)
                        await ui.run_javascript(f'window.scribeUploading = true; getElement({uploader.id}).$refs.qRef.upload();')
                        # Retention matches the backend's Job.deletion_date default (7 days).
                        ui.notify('Files are automatically deleted after 7 days.',
                                  icon='schedule', position='bottom', timeout=6000)
                    except ValueError as error:
                        ui.notify(str(error), type='warning')
                    finally:
                        starting = False
                        start_button.enable()

                def failed():
                    for item in batch:
                        if not item.received and item.phase == 'Uploading':
                            item.phase = 'Failed'
                            item.error = 'Transfer interrupted. Please upload this file again.'
                uploader.on('failed', failed)
                with ui.row().classes('w-full justify-end gap-2'):
                    ui.button('Cancel', on_click=lambda: overlay.set_visibility(False)).props('flat no-caps', remove='color')
                    start_button = ui.button('Upload', on_click=begin_upload).props('unelevated no-caps')
        overlay.on('keydown.esc', lambda: overlay.set_visibility(False))
        overlay.set_visibility(False)

        async def open_upload():
            if any(not u.received and u.phase == 'Uploading' for u in batch):
                ui.notify('An upload is already transferring. You can add more files when it finishes.')
                return
            uploader.reset()
            defaults = user_storage.get('upload_defaults', {})
            # Ignore language saved by earlier upload dialogs; User settings owns it.
            language.value = _default_transcription_language()
            output_format.value = defaults.get('output_format', 'Transcript')
            speakers.value = 0  # Speaker count is specific to this upload, never a saved default.
            verbatim.value = defaults.get('verbatim', False)
            remember.value = False
            update_verbatim()
            overlay.set_visibility(True)
            # Move focus out of the underlying iframe so Escape reaches this window.
            ui.run_javascript("requestAnimationFrame(() => document.getElementById('upload-settings-overlay')?.focus())")
            await refresh_upload_quota(quota_remaining, get_auth_header())
        ui.button(on_click=open_upload).props('id=background-upload-launcher').style('display:none')
        ui.add_body_html('''<script>
        window.scribeUploading = false;
        window.addEventListener('beforeunload', e => {
            if (window.scribeUploading) { e.preventDefault(); e.returnValue = ''; }
        });
        window.addEventListener('message', e => {
            const frame = document.getElementById('workspace-content');
            if (e.origin !== location.origin || e.source !== frame?.contentWindow) return;
            if (e.data === 'scribe:upload') document.getElementById('background-upload-launcher')?.click();
        });
        </script>''')
        async def track_navigation():
            await client.connected()
            await ui.run_javascript("""
                const frame = document.getElementById('workspace-content');
                frame.addEventListener('load', () => {
                    try {
                        const loc = frame.contentWindow.location;
                        if (loc.origin !== location.origin) return;
                        if (loc.pathname === '/' || loc.pathname === '/logout') {
                            window.location.href = loc.href;
                            return;
                        }
                        history.replaceState(null, '', '/workspace?view=' + encodeURIComponent(loc.pathname + loc.search));
                    } catch (_) { /* External pages are outside the application's frame. */ }
                });
            """)
        ui.timer(0.1, track_navigation, once=True)
        async def sync():
            transferring = any(not u.received and u.phase == 'Uploading' for u in batch)
            if transferring:
                try:
                    progress = await ui.run_javascript(f"getElement({uploader.id}).$refs.qRef.files.map(f => f.__progress || 0)", timeout=2)
                    for item, fraction in zip(batch, progress):
                        if not item.received:
                            item.progress = max(item.progress, min(100, max(0, int(float(fraction) * 100))))
                except (TimeoutError, RuntimeError):
                    pass  # A brief client disconnect must not fail the upload.
            ui.run_javascript('window.scribeUploading = ' + json.dumps(transferring) + ';')
        ui.timer(0.5, sync)
        async def reconcile_failures():
            for item in list(uploads):
                if item.phase == 'Failed' and (item.received or item.backend_id):
                    await finalize_failure(item, get_auth_header())
        ui.timer(30, reconcile_failures)
        ui.timer(30, token_refresh)
        def disconnected():
            for item in batch:
                if not item.received and item.phase == 'Uploading':
                    item.phase = 'Failed'
                    item.error = 'The upload tab was closed before the transfer finished. Upload the file again.'
        client.on_delete(disconnected)
