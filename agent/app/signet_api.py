"""HTTP routes under /signet/ for running SIGNET steps on HPC3 by hand from the app.

Full specification for clients (routes, bodies, states, errors, examples):
docs/SIGNET_STEP_API.md. Keep it in step with this file and signet_jobs.py.

These routes only translate HTTP into calls to agent.runtime.signet_jobs (and,
for creating runs, agent.tools.signet.configure_signet). They hold no business
rules: every check on run names, paths, settings and resources happens in the
service, so the app's buttons and any future AI tool share one code path.

Security comes from ChatHandler before a request reaches this module: the Host
must be 127.0.0.1:<port>, and requests must carry X-Chat-Token except for
ticketed result downloads and preview files. POST/PATCH must come from the app's
Origin. Bodies are JSON objects of at most 32 KB.

Every error reply is {"error": "<message for the user>", "code": "<machine code>"}:
  400 invalid_request   bad JSON, unknown field, value out of range, path not allowed
  403 forbidden         Host, Origin or token check failed (sent by ChatHandler)
  404 not_found         unknown route, run or step
  405 method_not_allowed the route exists but not for this method
  409 conflict          run exists, step already completed or still active, another step active
  412 not_ready         HPC3 not connected or not prepared
  500 internal_error    an unexpected error in this app (details go to the backend log only)
  502 remote_failed     an SSH or Slurm command on HPC3 failed
  504 read_timeout      reading saved remote results timed out
"""
from base64 import b64encode
from hashlib import sha256
import json
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile
import sys
import traceback
from urllib.parse import parse_qs

from agent.runtime import analysis_family, analysis_rerun, step_proposal
from agent.runtime import signet_jobs as jobs
from agent.runtime import ssh_transport
from agent.runtime import workspace_genotype
from agent.runtime import workspace_datasets
from agent.runtime import workspace_inputs
from agent.runtime import workspace_validation
from agent.runtime import workspace_history
from agent.runtime import workspace_logs
from agent.stage6 import result_assets
from agent.runtime.visualization import read_graph, threshold_counts
import agent.tools.signet as signet

MAX_BODY = 32768
STATUS = {'invalid_request': 400, 'needs_choice': 400, 'not_found': 404, 'conflict': 409, 'review_required': 409, 'not_ready': 412,
          'remote_failed': 502, 'read_timeout': 504}
_RUN_NAME = r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}'  # same rule as agent.tools.signet._name
_RUN = rf'(?P<run_id>{_RUN_NAME})'
_STEP = r'(?P<step>[a-z_]{1,32})'
_SESSION = re.compile(r'[a-f0-9-]{36}')  # same session IDs accepted by ChatHandler
_PREVIEW = re.compile(r'/signet/result-preview/(?P<ticket>[A-Za-z0-9_-]{32})/(?P<name>[A-Za-z0-9_.+/-]+)')
_NETWORK_HTML = re.compile(r'signet_top([1-9][0-9]*)_freq[0-9.eE+-]+\.html')
# PNG copies of SIGNET's own PDF plots, rendered on HPC3 at the end of -v.
_SIGNET_PLOT = re.compile(r'signet_(circular|enrichment_radar|enrichment_hist)_top([1-9][0-9]*)_freq[0-9.eE+-]+\.png')
_PREVIEW_TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
                  '.css': 'text/css; charset=utf-8', '.png': 'image/png'}
_EMBED_STYLE = b'''<style>
html,body,#htmlwidget_container{height:100%;margin:0!important;padding:0!important}
html,body{overflow:hidden}
.visNetwork.html-widget{height:100%!important}
</style>'''
_EMBED_SCRIPT = b'''
window.addEventListener('load', () => {
  const widget = document.querySelector('.visNetwork.html-widget');
  const network = widget && document.getElementById('graph' + widget.id)?.chart;
  if (!network) return;
  let draggingNode = false;
  const freeze = () => {
    clearTimeout(timer);
    network.off('stabilizationIterationsDone', freeze);
    network.setOptions({physics:{enabled:false}});
  };
  let timer = setTimeout(freeze, 4000);
  network.once('stabilizationIterationsDone', freeze);
  network.on('dragStart', ({nodes}) => {
    if (!nodes.length) return;
    draggingNode = true;
    clearTimeout(timer);
    network.off('stabilizationIterationsDone', freeze);
    network.setOptions({physics:{enabled:true}});
  });
  network.on('dragEnd', () => {
    if (!draggingNode) return;
    draggingNode = false;
    timer = setTimeout(freeze, 350);
  });
});
'''
_EMBED_HASH = b64encode(sha256(_EMBED_SCRIPT).digest()).decode('ascii')


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code = status, code


# ---------- request helpers ----------

def _body(handler, allowed, required=()):
    """Read the JSON object body; reject unknown or missing top-level fields."""
    try:
        size = int(handler.headers.get('Content-Length', '0') or 0)
    except ValueError:
        size = -1
    if not 0 <= size <= MAX_BODY:
        raise ApiError(400, 'invalid_request', f'The request body must be at most {MAX_BODY} bytes.')
    handler.connection.settimeout(10)
    raw = handler.rfile.read(size) if size else b'{}'
    try:
        value = json.loads(raw)
    except ValueError as error:
        raise ApiError(400, 'invalid_request', 'The request body is not valid JSON.') from error
    if not isinstance(value, dict):
        raise ApiError(400, 'invalid_request', 'The request body must be a JSON object.')
    unknown = set(value) - set(allowed)
    missing = set(required) - set(value)
    if unknown or missing:
        raise ApiError(400, 'invalid_request', 'Unknown fields: ' + ', '.join(sorted(unknown)) if unknown
                       else 'Missing fields: ' + ', '.join(sorted(missing)))
    return value


def _query(url, allowed):
    """Single-valued query parameters; unknown or repeated ones are rejected."""
    values = parse_qs(url.query, keep_blank_values=True)
    if set(values) - set(allowed) or any(len(v) != 1 for v in values.values()):
        raise ApiError(400, 'invalid_request', 'Allowed query parameters: ' + (', '.join(allowed) or 'none') + '.')
    return {key: value[0] for key, value in values.items()}


def _run_root(run_id):
    try:
        return signet._run(run_id)
    except ValueError as error:
        raise ApiError(404, 'not_found', f'No run named {run_id}.') from error


# ---------- catalog ----------

def get_catalog(handler, url):
    """GET /signet/catalog

    What the app may offer: each step's name, signet flag, cohort, required
    input keys (HPC3 file paths), settings it may change, default resources and
    their limits, and the outputs that must exist for success. The workflow
    panel builds its forms from this instead of hard-coding them.
    Response 200: {"steps": [...], "input_roots": [...], "states": [...]}
    """
    _query(url, ())
    return 200, jobs.catalog()


def get_reference_defaults(handler, url):
    _query(url, ())
    if not ssh_transport.available():
        raise jobs.StepError('not_ready', 'Connect to HPC3 to view the environment reference paths.')
    try:
        config = ssh_transport.setup_environment()
    except (ValueError, OSError) as error:
        if ssh_transport.is_timeout(error):
            raise jobs.StepError('read_timeout', 'Reading the environment reference paths on HPC3 timed out.' + jobs.SLOW_HPC3_SUFFIX) from error
        raise jobs.StepError('not_ready', 'Check the connected HPC3 environment to view its reference paths.') from error
    try:
        paths = workspace_inputs._references(config)
    except (jobs.StepError, ValueError, OSError) as error:
        if ssh_transport.is_timeout(error):
            raise jobs.StepError('read_timeout', 'Reading the environment reference paths on HPC3 timed out.' + jobs.SLOW_HPC3_SUFFIX) from error
        raise jobs.StepError('remote_failed', 'Could not read the environment reference paths on HPC3.') from error
    return 200, {'references': {'ref': paths['reference'], 'gmap': paths['genetic_map'], 'gtf': paths['annotation']}}


def list_datasets(handler, url):
    _query(url, ())
    return 200, {'datasets': workspace_datasets.list_datasets()}


def assign_history_dataset(handler, url, history_id):
    _query(url, ())
    return 200, workspace_history.assign_dataset(
        history_id, **_body(handler, ('dataset_id', 'revision'), required=('dataset_id', 'revision')),
        history_loader=handler.server.stage6.history)


def create_dataset(handler, url):
    _query(url, ())
    return 201, workspace_datasets.create_dataset(**_body(
        handler, ('name', 'folder', 'inputs', 'alternative_inputs'), required=('name',)))


def update_dataset(handler, url, dataset_id):
    _query(url, ())
    return 200, workspace_datasets.update_dataset(dataset_id, **_body(handler, ('inputs', 'references')))


def delete_dataset(handler, url, dataset_id):
    _query(url, ())
    return 200, workspace_datasets.delete_dataset(dataset_id)


def validate_dataset(handler, url, dataset_id):
    _query(url, ())
    return 200, workspace_validation.validate(dataset_id, **_body(handler, ('inputs', 'kind'), required=('inputs',)))


def _input_review(review, *args, **kwargs):
    try:
        return 200, review(*args, **kwargs)
    except (jobs.StepError, OSError) as error:
        if ssh_transport.is_timeout(error):
            raise jobs.StepError('read_timeout', 'Checking the input files on HPC3 timed out.' + jobs.SLOW_HPC3_SUFFIX) from error
        raise


def review_dataset_genotype(handler, url, dataset_id):
    _query(url, ())
    return _input_review(workspace_genotype.review_dataset, dataset_id, **_body(handler, ('inputs',), required=('inputs',)))


def submit_dataset_genotype(handler, url, dataset_id):
    _query(url, ())
    fields = ('run_id', 'inputs', 'settings', 'resources', 'review_token', 'acknowledge_warnings')
    return 202, workspace_genotype.submit_dataset(dataset_id, **_body(handler, fields, required=fields))


def review_genotype_example(handler, url):
    _query(url, ())
    return _input_review(workspace_genotype.review_example)


def submit_genotype_example(handler, url):
    _query(url, ())
    fields = ('run_id', 'inputs', 'settings', 'resources')
    return 202, workspace_genotype.submit_example(**_body(handler, fields, required=fields))


def review_genotype_retry(handler, url, run_id):
    query = _query(url, ('expected_job_id', 'expected_attempt'))
    attempt = query.get('expected_attempt', '')
    if set(query) != {'expected_job_id', 'expected_attempt'} or not re.fullmatch(r'[0-9]{1,4}', attempt):
        raise ApiError(400, 'invalid_request', 'Provide the displayed Stage 1 job ID and attempt number.')
    return _input_review(workspace_genotype.review_genotype_retry, run_id, query['expected_job_id'], int(attempt))


def submit_genotype_retry(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'settings', 'resources', 'review_token', 'expected_job_id', 'expected_attempt', 'acknowledge_warnings')
    return 202, workspace_genotype.submit_genotype_retry(run_id, **_body(handler, fields, required=fields))


def review_expression_example(handler, url, run_id):
    _query(url, ())
    return _input_review(workspace_genotype.review_expression, run_id)


def submit_expression_example(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'settings', 'resources')
    return 202, workspace_genotype.submit_expression(run_id, **_body(handler, fields, required=fields))


def review_adjust_example(handler, url, run_id):
    query = _query(url, ('clinical', 'choices', 'gender_column'))
    try:
        choices = json.loads(query['choices']) if 'choices' in query else None
    except ValueError as error:
        raise ApiError(400, 'invalid_request', 'Clinical choices must be a JSON object.') from error
    return _input_review(workspace_genotype.review_adjust, run_id, query.get('clinical'), choices,
                         gender_column=query.get('gender_column'))


def submit_adjust_example(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'options', 'resources', 'review_token')
    body = _body(handler, (*fields, 'choices', 'gender_column'), required=fields)
    if not isinstance(body['review_token'], str) or not re.fullmatch(r'[a-f0-9]{64}', body['review_token']):
        raise ApiError(400, 'invalid_request', 'Check the clinical file and confirm the current review before submitting.')
    return 202, workspace_genotype.submit_adjust(run_id, **body)


def review_cis_example(handler, url, run_id):
    _query(url, ())
    return _input_review(workspace_genotype.review_cis, run_id)


def submit_cis_example(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'settings', 'resources')
    return 202, workspace_genotype.submit_cis(run_id, **_body(handler, fields, required=fields))


def review_network_example(handler, url, run_id):
    _query(url, ())
    return _input_review(workspace_genotype.review_network, run_id)


def submit_network_example(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'settings', 'resources')
    return 202, workspace_genotype.submit_network(run_id, **_body(handler, fields, required=fields))


def review_visualize_example(handler, url, run_id):
    query = _query(url, ('freq', 'ntop'))
    return _input_review(workspace_genotype.review_visualize, run_id, query.get('freq'), query.get('ntop'))


def submit_visualize_example(handler, url, run_id):
    _query(url, ())
    fields = ('inputs', 'settings', 'resources')
    return 202, workspace_genotype.submit_visualize(run_id, **_body(handler, fields, required=fields))


# ---------- runs (local; includes signet -s) ----------

def _runs(session):
    """Yield valid local run roots, optionally limited to one saved conversation."""
    folder = signet.PROJECT / 'runs'
    for path in sorted(folder.iterdir() if folder.is_dir() else (), key=lambda p: p.name):
        manifest = path / 'manifest.json'
        if not re.fullmatch(_RUN_NAME, path.name) or path.is_symlink() or not manifest.is_file():
            continue
        try:
            root = _run_root(path.name)
        except ApiError as error:
            if error.status == 404:
                continue
            raise
        linked = jobs.analysis_session(root)
        if session is None or linked == session:
            yield root, manifest, linked


def list_runs(handler, url):
    """List local runs with their last saved step states."""
    session = _query(url, ('session',)).get('session')
    if session is not None and not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'Invalid conversation session.')
    runs = [{'run_id': root.name, 'cohort': json.loads(manifest.read_text()).get('cohort'),
             'created_at': int(manifest.stat().st_mtime), 'session': linked,
             'steps': {name: record['state'] for name, record in jobs.run_records(root).items()}}
            for root, manifest, linked in _runs(session)]
    runs.sort(key=lambda item: item['created_at'], reverse=True)
    return 200, {'runs': runs}


def review_rerun(handler, url, run_id, step):
    from agent.runtime import workspace_rerun
    _query(url, ())
    return 200, workspace_rerun.review(run_id, step)


def create_rerun(handler, url, run_id, step):
    from agent.runtime import workspace_rerun
    _query(url, ())
    body = _body(handler, ('new_run_id', 'revision', 'parameters'), required=('new_run_id', 'revision', 'parameters'))
    return 201, workspace_rerun.create(run_id, step, **body)


def submit_rerun(handler, url, run_id):
    from agent.runtime import workspace_rerun
    _query(url, ())
    body = _body(handler, ('confirmed',), required=('confirmed',))
    return 202, workspace_rerun.submit(run_id, body['confirmed'])


def get_progress(handler, url):
    """Read compact progress for one conversation, even during an HPC3 transfer."""
    session = _query(url, ('session',)).get('session', '')
    if not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'A valid conversation session is required.')
    analyses = []
    labels = analysis_family.labels(session)
    for root, manifest, _ in _runs(session):
        cohort = json.loads(manifest.read_text()).get('cohort')
        if cohort == 'TCGA':
            records = jobs.run_records(root)
            upcoming = step_proposal.next_step(records)
            analyses.append({'run_id': root.name, 'next_step': upcoming,
                             'proposal': step_proposal.view(root, upcoming) if upcoming else None,
                             'resource_limits': jobs.STEPS[upcoming].limits if upcoming else None,
                             'genotype_proposal': step_proposal.view(root),
                             **jobs.analysis_view(root, cohort, records, include_attempts=False),
                             'family': labels.get(root.name, {})})
    return 200, {'analyses': analyses}


def create_run(handler, url):
    """POST /signet/runs   body {"run_id": "luad_t1", "cohort": "TCGA" | "GTEx"}

    Create a new isolated local run: copies the audited SIGNET scripts and a
    fresh config.ini into runs/<run_id>. Never overwrites an existing run.
    Response 201: {"run_id", "cohort", "settings"}
    Errors: 400 bad name or cohort; 409 a run with this name already exists.
    """
    _query(url, ())
    body = _body(handler, ('run_id', 'cohort'), required=('run_id',))
    run_id, cohort = body['run_id'], body.get('cohort', 'TCGA')
    if isinstance(run_id, str) and (signet.PROJECT / 'runs' / run_id).exists():
        raise ApiError(409, 'conflict', f'A run named {run_id} already exists; choose another name.')
    result = signet.configure_signet(run_id, cohort)
    if result['status'] != 'created':
        raise ApiError(400, 'invalid_request', result.get('error', 'Could not create the run.'))
    return 201, {'run_id': run_id, 'cohort': cohort, 'settings': result['settings']}


def start_analysis(handler, url):
    """POST /signet/analyses   body {"session": "<conversation>", "mode": "example" | "custom"}

    Start a TCGA analysis from the Workflow panel, as the assistant does with
    configure_signet and propose_hpc3_genotype: create a fresh run, link it to the
    conversation and prepare its first confirmation card. Nothing is submitted; the
    researcher still reviews and confirms the card in chat. A short note is added to
    the conversation (saving a new one), so the card and the assistant share context.
    Response 201: {"run_id", "proposal"}
    Errors: 400 bad session or mode; 409 a chat turn is running; 412 HPC3 not ready.
    """
    _query(url, ())
    body = _body(handler, ('session', 'mode'), required=('session', 'mode'))
    session, mode = body['session'], body['mode']
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'Invalid conversation session.')
    if mode not in ('example', 'custom'):
        raise ApiError(400, 'invalid_request', 'mode must be example or custom.')
    if analysis_family.original(session):
        raise ApiError(409, 'conflict', 'This conversation already has an analysis. '
                                        'Start a new conversation for a new analysis.')
    jobs._environment()  # 412 before anything is created when HPC3 is not ready
    server = handler.server
    if not server.turn_lock.acquire(blocking=False):
        raise ApiError(409, 'conflict', 'A chat turn is still running; start the analysis when it finishes.')
    try:
        base = time.strftime('tcga-%Y%m%d-%H%M%S')
        run_id, number = base, 1
        while (signet.PROJECT / 'runs' / run_id).exists():
            number += 1
            run_id = f'{base}-{number}'
        created = signet.configure_signet(run_id, 'TCGA')
        if created['status'] != 'created':
            raise ApiError(400, 'invalid_request', created.get('error', 'Could not create the run.'))
        proposal = step_proposal.prepare(run_id, session, mode, allow_unlinked=True)
        from google.genai import types
        data = '官方示範資料' if mode == 'example' else '自己的資料'
        server.histories.setdefault(session, []).extend([
            types.Content(role='user', parts=[types.Part(text=f'（從 Workflow 面板）開始 TCGA 分析：{data}。')]),
            types.Content(role='model', parts=[types.Part(text=f'已建立分析 {run_id}，第一階段（-g）的確認卡已準備好。'
                                                               '請檢查輸入與設定後按確認；尚未送出任何工作。')])])
        server.active_session = session
        server.save_state()
    finally:
        server.turn_lock.release()
    return 201, {'run_id': run_id, 'proposal': proposal}


def get_run(handler, url, run_id):
    """GET /signet/runs/{run_id}

    One run's current config.ini settings and the full record of each step
    submitted to HPC3 (state, job ID, timestamps, validation). Local files only.
    Response 200: {"run_id", "cohort", "settings": {...}, "steps": {"expression": {...}}, "analysis": {...}}
    Errors: 404 unknown run.
    """
    _query(url, ())
    root = _run_root(run_id)
    settings = signet._settings(root)
    records = jobs.run_records(root)
    cohort = settings.get('cohort')
    return 200, {'run_id': run_id, 'cohort': cohort, 'settings': settings, 'steps': records,
                 'analysis': jobs.analysis_view(root, cohort, records)}


def link_conversation(handler, url, run_id):
    """Associate an existing run with a saved conversation without touching HPC3."""
    _query(url, ())
    session = _body(handler, ('session',), required=('session',))['session']
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'Invalid conversation session.')
    server = handler.server
    if session not in server.histories:
        raise ApiError(404, 'not_found', 'No such conversation.')
    return 200, jobs.link_conversation(run_id, session)


def step_action(handler, url, run_id, action, step='genotype', rerun=None):
    """Create, decline, or consume a conversation’s confirmation."""
    _query(url, ())
    required = {
        'prepare': ('session',),
        'decline': ('session', 'proposal_id'),
        'confirm': ('session', 'proposal_id', 'inputs', 'settings', 'resources'),
    }[action]
    optional = {'prepare': () if rerun else ('mode',), 'decline': (), 'confirm': ('options', 'choices')}[action]
    body = _body(handler, required + optional, required=required)
    session = body.pop('session')
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'Invalid conversation session.')
    if rerun:
        if action == 'prepare':
            return 200, analysis_rerun.prepare(run_id, session, step)
        return 202, analysis_rerun.confirm(run_id, session, step, **body)
    if action == 'prepare':
        return 200, step_proposal.prepare(run_id, session, body.get('mode'), step_name=step)
    if action == 'decline':
        return 200, step_proposal.decline(run_id, session, body['proposal_id'], step_name=step)
    return 202, step_proposal.confirm(run_id, session, **body, step_name=step)


def _finished_analysis(run_id, session):
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ApiError(400, 'invalid_request', 'Invalid conversation session.')
    root = _run_root(run_id)
    step_proposal.require_owner(root, session)
    records = jobs.run_records(root)
    if step_proposal.next_step(records) is not None:
        raise ApiError(409, 'conflict', 'Complete all six analysis stages first.')
    return root, records


def get_results(handler, url, run_id):
    session = _query(url, ('session',)).get('session')
    root, records = _finished_analysis(run_id, session)
    settings = records['visualize']['settings']
    graph = read_graph(root / jobs.STEPS['visualize'].download / 'signet-edges.csv', int(settings['ntop']))
    previews, images = _issue_previews(handler.server, root, records['visualize'].get('outputs', ()))
    try:
        # Optional: the card still shows the network if the -n matrix cannot be read.
        thresholds = threshold_counts(root / jobs.STEPS['network'].download / 'signet_Afreq')
    except (OSError, ValueError):
        thresholds = None
    return 200, {'graph': graph, 'previews': previews, 'images': images, 'thresholds': thresholds,
                 'freq': float(settings['freq'])}


def _issue_previews(server, root, outputs):
    directory = jobs.STEPS['visualize'].download
    paths = []
    for name in outputs:
        path = Path(name)
        if path.is_relative_to(directory) and '..' not in path.parts:
            paths.append(path.relative_to(directory))
    plots, images = [], []
    for path in paths:
        match = _NETWORK_HTML.fullmatch(path.name)
        image = _SIGNET_PLOT.fullmatch(path.name)
        if path.parent != Path('.') or not (match or image):
            continue
        try:
            if not signet._no_links(root / directory / path).is_file():
                continue
        except ValueError:
            continue
        if match:
            plots.append((int(match[1]), path))
        else:
            images.append((image[1], int(image[2]), path))
    if not plots and not images:
        return [], []
    assets = {plot.stem + '_files' for _, plot in plots}
    files = {plot.as_posix(): plot for _, plot in plots}
    files.update({path.as_posix(): path for _, _, path in images})
    for path in paths:
        if path.parts and path.parts[0] in assets and path.suffix in ('.js', '.css', '.png'):
            files[path.as_posix()] = path
    ticket = secrets.token_urlsafe(24)
    with server.analysis_download_lock:
        now = time.monotonic()
        server.analysis_previews = {
            key: grant for key, grant in server.analysis_previews.items() if grant[0] > now
        }
        server.analysis_previews[ticket] = (now + 300, root / directory, files)
    order = ('circular', 'enrichment_hist', 'enrichment_radar')
    return ([{'subnetwork': number, 'url': f'/signet/result-preview/{ticket}/{plot.name}'}
             for number, plot in sorted(plots)],
            [{'kind': kind, 'subnetwork': number, 'url': f'/signet/result-preview/{ticket}/{path.name}'}
             for kind, number, path in sorted(images, key=lambda item: (item[1], order.index(item[0])))])


def preview_result(handler, url):
    """Serve an exported widget and its recorded dependencies to a sandboxed frame."""
    try:
        _query(url, ())
        match = _PREVIEW.fullmatch(url.path)
        with handler.server.analysis_download_lock:
            grant = handler.server.analysis_previews.get(match['ticket']) if match else None
        if grant is None or grant[0] <= time.monotonic():
            raise ApiError(403, 'forbidden', 'Open the analysis results again to load the original graph.')
        _, directory, files = grant
        relative = files.get(match['name'])
        if relative is None:
            raise ApiError(404, 'not_found', 'No such preview file.')
        path = signet._no_links(directory / relative)
        data = path.read_bytes()
        if path.suffix == '.html':
            data = data.replace(b'</head>', _EMBED_STYLE + b'<script>' + _EMBED_SCRIPT + b'</script></head>', 1)
        origin = f'http://127.0.0.1:{handler.server.server_port}'
        asset_source = f"{origin}/signet/result-preview/{match['ticket']}/"
        handler.send_response(200)
        handler.send_header('Content-Type', _PREVIEW_TYPES[path.suffix])
        handler.send_header('Content-Length', str(len(data)))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Referrer-Policy', 'no-referrer')
        # The upstream widget evaluates JavaScript inside this opaque-origin frame.
        handler.send_header('Content-Security-Policy',
                            f"sandbox allow-scripts; default-src 'none'; "
                            f"script-src {asset_source} 'unsafe-eval' 'sha256-{_EMBED_HASH}'; "
                            f"style-src {asset_source} 'unsafe-inline'; img-src {asset_source} data:; "
                            f"frame-ancestors {origin}; base-uri 'none'; form-action 'none'")
        handler.end_headers()
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        return
    except ApiError as error:
        return _reply(handler, error.status, error.code, str(error))
    except (OSError, ValueError):
        return _reply(handler, 404, 'not_found', 'The recorded preview file is unavailable.')


def issue_download(handler, url, run_id):
    _query(url, ())
    session = _body(handler, ('session',), required=('session',))['session']
    _finished_analysis(run_id, session)
    ticket = secrets.token_urlsafe(24)
    server = handler.server
    with server.analysis_download_lock:
        now = time.monotonic()
        server.analysis_downloads = {
            key: value for key, value in server.analysis_downloads.items() if value[0] > now
        }
        if len(server.analysis_downloads) >= 32:
            raise ApiError(409, 'conflict', 'Too many pending downloads.')
        server.analysis_downloads[ticket] = (now + 60, run_id, session)
    return 200, {'url': '/signet/result-download?ticket=' + ticket}


def download_results(handler, url):
    """Stream a local ZIP using a single-use ticket from the authenticated chat."""
    try:
        ticket = _query(url, ('ticket',)).get('ticket')
        with handler.server.analysis_download_lock:
            grant = handler.server.analysis_downloads.pop(ticket, None)
        if grant is None or grant[0] <= time.monotonic():
            raise ApiError(403, 'forbidden', 'Request a new result download from the chat.')
        _, run_id, session = grant
        root, records = _finished_analysis(run_id, session)
        with tempfile.TemporaryFile() as archive:
            with ZipFile(archive, 'w') as zip_file:
                for stage in jobs.ANALYSIS_STEPS:
                    if stage not in jobs.DOWNLOADED_STEPS:
                        continue   # person-level results stay on HPC3
                    for name in records[stage].get('outputs', ()):
                        relative = Path(name)
                        if (relative.is_absolute() or '..' in relative.parts or chr(92) in name
                                or not relative.is_relative_to(jobs.STEPS[stage].download)):
                            raise ApiError(409, 'conflict', 'A recorded result path is invalid.')
                        path = signet._no_links(root / relative)
                        if not path.is_file():
                            raise ApiError(409, 'conflict', 'A recorded result file is missing.')
                        zip_file.write(path, relative.as_posix())
            size = archive.tell()
            archive.seek(0)
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/zip')
            handler.send_header('Content-Disposition', f'attachment; filename="{run_id}-results.zip"')
            handler.send_header('Content-Length', str(size))
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('X-Content-Type-Options', 'nosniff')
            handler.end_headers()
            try:
                shutil.copyfileobj(archive, handler.wfile)
            except (BrokenPipeError, ConnectionResetError):
                return
    except jobs.StepError as error:
        return _reply(handler, STATUS[error.code], error.code, str(error), error.details)
    except ApiError as error:
        return _reply(handler, error.status, error.code, str(error))
    except (OSError, ValueError):
        return _reply(handler, 409, 'conflict', 'Could not read the recorded results.')


def update_settings(handler, url, run_id):
    """PATCH /signet/runs/{run_id}/settings   body {"values": {"restrict.tcga": 1}}

    The app's `signet -s`: change settings in the run's local config.ini. Only
    keys listed under "settings" in the catalog are accepted, each with its own
    rule (e.g. restrict.tcga is "no" or a chromosome 1-22). The new file is sent
    to HPC3 with the next step that is submitted.
    Response 200: {"settings": {...}}
    Errors: 400 key not allowed or bad value; 404 unknown run;
            409 a step of this run is still active.
    """
    _query(url, ())
    body = _body(handler, ('values',), required=('values',))
    return 200, {'settings': jobs.update_settings(run_id, body['values'])}


# ---------- steps (HPC3) ----------

def submit_step(handler, url, run_id, step):
    """POST /signet/runs/{run_id}/steps/{step}
       body {"inputs": {"gexp.file": "/pub/.../example_gexp", "pmap.file": "/pub/.../gencode.v22.annotation.gtf"},
             "resources": {"cpus": 4, "mem_gb": 16, "hours": 2},   (optional)
             "options": {"npc": 3}}                                (optional; only steps with prompts, e.g. adjust)

    Start one SIGNET step on HPC3 as a Slurm job. Inputs must be HPC3 files
    under the workspace refdata/, the SIGNET example/ folder or this run's own
    HPC3 folder. Options answer SIGNET's interactive questions (the catalog
    lists them with rules and defaults). Uploads the run, writes the job
    script, runs sbatch, and returns as soon as Slurm accepts the job; follow
    it with the status route.
    Response 202: the step record with "state": "submitted" and "job_id"
    (or "state": "unknown" if the connection dropped during sbatch; check
    status, never resubmit).
    Errors: 400 bad input path, resources or options, wrong cohort, input missing on HPC3,
            an earlier step this one needs has not completed in this run;
            404 unknown run or step; 409 step already completed or still active, or another step active;
            412 HPC3 not connected or container missing; 502 upload or sbatch failed.
    Retry: a failed or cancelled step may be submitted again in the same run. The earlier
    attempt is kept (steps/<step>.attempt<N>.json here, steps/<step>.attempt<N>.* on HPC3)
    and the new record carries "attempt" and "previous_job_id".
    """
    _query(url, ())
    body = _body(handler, ('inputs', 'resources', 'options'), required=('inputs',))
    return 202, jobs.submit(run_id, step, body['inputs'], body.get('resources'), body.get('options'))


def get_step(handler, url, run_id, step):
    """GET /signet/runs/{run_id}/steps/{step}?refresh=1

    The step's state: submitted, pending, running, validating, completed,
    failed, cancelled or unknown, plus slurm_state, job_id, timestamps and,
    when it ends, missing_outputs / failure_hints. Slurm is asked at most once
    every 15 s per step; refresh=1 asks now. When the job has ended, this call
    checks the outputs and logs and, on success, downloads the results into the
    local run (so it may take a little longer once).
    An absent or incomplete exit marker keeps the step validating. A successful
    visualization with missing outputs stays validating for up to two minutes
    from the first missing-file check. Normal polling also rechecks old
    visualization records that failed solely because outputs were missing.
    refresh=1 also rechecks failures caused by unconfirmed artifacts.
    Response 200: the step record. If HPC3 cannot be reached, the last known
    record with "connection": "interrupted".
    Errors: 404 unknown run, step, or a step never submitted; 412 not connected.
    """
    query = _query(url, ('refresh',))
    if query.get('refresh', '0') not in ('0', '1'):
        raise ApiError(400, 'invalid_request', 'refresh must be 0 or 1.')
    record = jobs.status(run_id, step, refresh=query.get('refresh') == '1')
    return 200, {**record, 'output_revalidation': jobs.output_revalidation(record)}


def revalidate_step(handler, url, run_id, step):
    _query(url, ())
    body = _body(handler, ('expected_job_id', 'expected_attempt'), required=('expected_job_id', 'expected_attempt'))
    record = jobs.revalidate(run_id, step, **body)
    return 200, {**record, 'output_revalidation': jobs.output_revalidation(record)}


def reconcile_submission(handler, url, run_id, step):
    from agent.runtime.submission_recovery import reconcile
    _query(url, ())
    body = _body(handler, ('expected_job_id', 'expected_attempt', 'action', 'confirmed'),
                 required=('expected_job_id', 'expected_attempt', 'action'))
    return 200, reconcile(run_id, step, **body)


def cancel_step(handler, url, run_id, step):
    """POST /signet/runs/{run_id}/steps/{step}/cancel

    Cancel the step's own Slurm job. The job name is checked on HPC3 first
    (signet-<step>-<run_id>), so no other job can be cancelled. If the job has
    already left the queue, the reply reports how it actually ended instead.
    An optional paired expected_job_id/expected_attempt body guards the displayed
    target; an empty body keeps legacy callers working.
    Response 200: the step record ("cancelling" until termination is confirmed,
    "cancelled", or the actual final state if it ended first).
    Errors: 400 invalid guard; 404 never submitted; 409 changed/finished target, or no job ID yet;
            412 not connected; 502 scancel failed.
    """
    _query(url, ())
    body = _body(handler, ('expected_job_id', 'expected_attempt'))
    if body and (set(body) != {'expected_job_id', 'expected_attempt'} or any(value is None for value in body.values())):
        raise ApiError(400, 'invalid_request', 'Provide the displayed job ID and attempt number together, or an empty legacy body.')
    return 200, jobs.cancel(run_id, step, **body)


def get_log(handler, url, run_id, step):
    """GET /signet/runs/{run_id}/steps/{step}/log?stream=out|err&lines=50

    The last lines of the job's standard output (out, default) or standard
    error (err) on HPC3; lines is 1-200 (default 50). Read-only.
    Response 200: {"lines": ["..."], "truncated": true|false}
    Errors: 400 bad stream or lines; 404 never submitted; 412 not connected.
    """
    query = _query(url, ('stream', 'lines'))
    lines = query.get('lines', '50')
    if not re.fullmatch(r'[0-9]{1,3}', lines):
        raise ApiError(400, 'invalid_request', 'lines must be a whole number from 1 to 200.')
    return 200, jobs.read_log(run_id, step, query.get('stream', 'out'), int(lines))


def _log_query(url, required):
    query = _query(url, (*required, 'stream', 'lines'))
    if not set(required).issubset(query):
        raise ApiError(400, 'invalid_request', 'Provide the displayed log target identity.')
    lines = query.get('lines', '50')
    if not re.fullmatch(r'[0-9]{1,3}', lines) or not 1 <= int(lines) <= 200:
        raise ApiError(400, 'invalid_request', 'lines must be an integer from 1 to 200.')
    return query, int(lines)


def get_history_log(handler, url, history_id, step):
    query, lines = _log_query(url, ('attempt', 'job_id', 'identity'))
    attempt = query['attempt']
    if attempt != 'unknown' and (not re.fullmatch(r'[0-9]{1,4}', attempt) or not 1 <= int(attempt) <= workspace_history.MAX_ATTEMPTS):
        raise ApiError(400, 'invalid_request', 'attempt must be unknown or an integer from 1 to 1000.')
    return 200, workspace_logs.read_step(history_id, step, None if attempt == 'unknown' else int(attempt),
        query['job_id'], query['identity'], query.get('stream', 'out'), lines, history_loader=handler.server.stage6.history)


def get_operation_log(handler, url, history_id, operation):
    query, lines = _log_query(url, ('identity', 'record_revision'))
    return 200, workspace_logs.read_operation(history_id, operation, query['identity'], query['record_revision'],
        query.get('stream', 'out'), lines, history_loader=handler.server.stage6.history)


def get_stage6_assets(handler, url, history_id):
    query = _query(url, ('identity', 'revision'))
    return 200, result_assets.manager(handler.server).metadata(history_id, query.get('identity'), query.get('revision'))


def issue_stage6_download(handler, url, history_id):
    _query(url, ())
    body = _body(handler, ('identity', 'revision', 'asset'), required=('identity',))
    asset = body.get('asset')
    if asset is not None and (not isinstance(asset, str) or not asset.endswith('.pdf')):
        raise ApiError(400, 'invalid_request', 'Select an original PDF figure from this result.')
    return 200, result_assets.manager(handler.server).issue_download(history_id, body['identity'], asset, body.get('revision'))


def serve_result_asset(handler, url):
    """Ticket-only GETs for opaque-origin frames and one-use browser downloads.

    ChatHandler still checks the exact local Host before dispatching here. The
    page token and Origin are required to issue these short-lived grants.
    """
    try:
        assets = result_assets.manager(handler.server)
        preview = result_assets.PREVIEW_PATH.fullmatch(url.path)
        if preview:
            _query(url, ())
            origin = f'http://127.0.0.1:{handler.server.server_port}'
            data, content_type, csp = assets.preview(preview['ticket'], preview['name'], origin)
            filename = None
        elif url.path == '/stage6/result-download':
            query = _query(url, ('ticket',))
            ticket = query.get('ticket', '')
            if not result_assets.TICKET.fullmatch(ticket):
                raise ApiError(400, 'invalid_request', 'Invalid result download link.')
            data, filename, content_type = assets.download(ticket)
            csp = "sandbox; default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        else:
            raise ApiError(404, 'not_found', 'No such result asset.')
        handler.send_response(200)
        handler.send_header('Content-Type', content_type)
        handler.send_header('Content-Length', str(len(data)))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Referrer-Policy', 'no-referrer')
        handler.send_header('Content-Security-Policy', csp)
        if filename:
            handler.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        handler.end_headers()
        handler.wfile.write(data)
    except (BrokenPipeError, ConnectionResetError):
        return
    except jobs.StepError as error:
        return handler.json_response({'error': str(error), 'code': error.code}, STATUS.get(error.code, 400))
    except ApiError as error:
        return handler.json_response({'error': str(error), 'code': error.code}, error.status)
    except (OSError, ValueError):
        return handler.json_response({'error': 'The original result asset is unavailable.', 'code': 'not_found'}, 404)


# Each path pattern maps HTTP methods to the function above that serves it.
ROUTES = [
    (re.compile(r'/signet/progress'), {'GET': get_progress}),
    (re.compile(r'/signet/catalog'), {'GET': get_catalog}),
    (re.compile(rf'/signet/history/(?P<history_id>{workspace_history.HISTORY_ID})/stage6/assets'),
     {'GET': get_stage6_assets}),
    (re.compile(rf'/signet/history/(?P<history_id>{workspace_history.HISTORY_ID})/stage6/assets/download'),
     {'POST': issue_stage6_download}),
    (re.compile(rf'/signet/history/(?P<history_id>{workspace_history.HISTORY_ID})/dataset'),
     {'PATCH': assign_history_dataset}),
    (re.compile(rf'/signet/history/(?P<history_id>{workspace_history.HISTORY_ID})/steps/{_STEP}/log'),
     {'GET': get_history_log}),
    (re.compile(rf'/signet/history/(?P<history_id>{workspace_history.HISTORY_ID})/operations/(?P<operation>{_RUN_NAME})/log'),
     {'GET': get_operation_log}),
    (re.compile(r'/signet/references'), {'GET': get_reference_defaults}),
    (re.compile(r'/signet/datasets'), {'GET': list_datasets, 'POST': create_dataset}),
    (re.compile(rf'/signet/datasets/(?P<dataset_id>{_RUN_NAME})'), {'PATCH': update_dataset, 'DELETE': delete_dataset}),
    (re.compile(rf'/signet/datasets/(?P<dataset_id>{_RUN_NAME})/validate'), {'POST': validate_dataset}),
    (re.compile(rf'/signet/datasets/(?P<dataset_id>{_RUN_NAME})/genotype/review'), {'POST': review_dataset_genotype}),
    (re.compile(rf'/signet/datasets/(?P<dataset_id>{_RUN_NAME})/genotype'), {'POST': submit_dataset_genotype}),
    (re.compile(r'/signet/genotype/example'), {'GET': review_genotype_example, 'POST': submit_genotype_example}),
    (re.compile(rf'/signet/runs/{_RUN}/genotype/retry'), {'GET': review_genotype_retry, 'POST': submit_genotype_retry}),
    (re.compile(rf'/signet/runs/{_RUN}/expression/example'),
     {'GET': review_expression_example, 'POST': submit_expression_example}),
    (re.compile(rf'/signet/runs/{_RUN}/adjust/example'),
     {'GET': review_adjust_example, 'POST': submit_adjust_example}),
    (re.compile(rf'/signet/runs/{_RUN}/cis/example'),
     {'GET': review_cis_example, 'POST': submit_cis_example}),
    (re.compile(rf'/signet/runs/{_RUN}/network/example'),
     {'GET': review_network_example, 'POST': submit_network_example}),
    (re.compile(rf'/signet/runs/{_RUN}/visualize/example'),
     {'GET': review_visualize_example, 'POST': submit_visualize_example}),
    (re.compile(rf'/signet/runs/{_RUN}/rerun/submit'), {'POST': submit_rerun}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/rerun'), {'GET': review_rerun, 'POST': create_rerun}),
    (re.compile(r'/signet/runs'), {'GET': list_runs, 'POST': create_run}),
    (re.compile(r'/signet/analyses'), {'POST': start_analysis}),
    (re.compile(rf'/signet/runs/{_RUN}'), {'GET': get_run}),
    (re.compile(rf'/signet/runs/{_RUN}/conversation'), {'PATCH': link_conversation}),
    (re.compile(rf'/signet/runs/{_RUN}/genotype-proposal/(?P<action>prepare|decline|confirm)'), {'POST': step_action}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/proposal/(?P<action>prepare|decline|confirm)'), {'POST': step_action}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/(?P<rerun>rerun)/(?P<action>prepare|confirm)'), {'POST': step_action}),
    (re.compile(rf'/signet/runs/{_RUN}/results'), {'GET': get_results}),
    (re.compile(rf'/signet/runs/{_RUN}/results/download'), {'POST': issue_download}),
    (re.compile(rf'/signet/runs/{_RUN}/settings'), {'PATCH': update_settings}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}'), {'GET': get_step, 'POST': submit_step}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/reconcile'), {'POST': reconcile_submission}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/cancel'), {'POST': cancel_step}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/revalidate'), {'POST': revalidate_step}),
    (re.compile(rf'/signet/runs/{_RUN}/steps/{_STEP}/log'), {'GET': get_log}),
]


def handle(handler, method, url):
    """Serve one /signet/ request that ChatHandler has already checked; always writes a JSON reply."""
    try:
        for pattern, methods in ROUTES:
            match = pattern.fullmatch(url.path)
            if match:
                if method not in methods:
                    raise ApiError(405, 'method_not_allowed', f'{method} is not supported here.')
                status, value = methods[method](handler, url, **match.groupdict())
                return handler.json_response(value, status)
        raise ApiError(404, 'not_found', 'No such SIGNET API.')
    except jobs.StepError as error:
        return _reply(handler, STATUS[error.code], error.code, str(error), error.details)
    except ApiError as error:
        return _reply(handler, error.status, error.code, str(error))
    except Exception:
        # Never drop the connection without a reply; keep internals out of the page.
        traceback.print_exc(file=sys.stderr)
        return _reply(handler, 500, 'internal_error',
                      'Unexpected error in the app; the request may not have finished. Check the run state before retrying.')


def _reply(handler, status, code, message, details=None):
    reply = {'error': message, 'code': code}
    if details is not None:
        reply['details'] = details
    data = json.dumps(reply, ensure_ascii=False).encode()
    handler._headers(status, 'application/json; charset=utf-8', len(data))
    handler.wfile.write(data)
