#!/usr/bin/env python3
"""Local, versioned project handoff packets. Python 3.9+, standard library only."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid

DEFAULT_STORE = Path.home() / '.local/share/agent-handoff/projects'
TEXT_LIMIT = 1024 * 1024
FILE_LIMIT = 64 * 1024 * 1024
BUNDLE_NAME = re.compile(r'\d{8}T\d{12}Z-[a-f0-9]{8}')
COLLAB_REF = re.compile(r'(?:run|batch|case|discussion):[a-f0-9]{32}')
DIGEST = re.compile(r'[a-f0-9]{64}')
ARRAY_FIELDS = ['acceptance', 'constraints', 'decisions', 'completed',
                'in_progress', 'next_steps', 'verification', 'running_jobs',
                'artifacts', 'open_questions', 'context_links']
LABELS = ['验收标准', '约束与授权范围', '已确定的决定及理由', '已完成',
          '进行中', '下一步（按顺序）', '验证记录及未验证项', '后台与远程任务',
          '关键文件与产物', '待确认问题和信息缺口', '原始资料与会话索引']
SECRET_PATTERNS = [
    r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',
    r'\b(?:sk-|ghp_|github_pat_|AIza|GOCSP-)[A-Za-z0-9_-]{20,}',
    r'\bAKIA[A-Z0-9]{16}\b',
    r'(?i)\bBearer\s+[A-Za-z0-9._~+/-]{16,}',
    r'https?://[^\s/:]+:[^\s/@]+@',
]
ASSIGNED_SECRET = re.compile(
    r'(?i)(?:api[_-]?key|auth[_-]?token|password|secret)\s*[=:]\s*[\"\']?([A-Za-z0-9_./+=~-]{16,})')


def dumps(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


def read_json(path):
    p = Path(path).expanduser()
    if p.stat().st_size > TEXT_LIMIT:
        raise ValueError('JSON exceeds 1 MiB limit')
    value = json.loads(p.read_text(encoding='utf-8-sig'))
    if not isinstance(value, dict):
        raise ValueError('Expected a JSON object')
    return value


def project_path(value):
    p = Path(value).expanduser().resolve()
    if not p.is_dir():
        raise ValueError('Project directory does not exist locally; use a local coordination folder for remote work')
    return p


def contains_secret(text):
    if any(re.search(pattern, text) for pattern in SECRET_PATTERNS):
        return True
    for match in ASSIGNED_SECRET.finditer(text):
        value = match.group(1)
        # Explicit POSIX path markers also cover extensionless configuration
        # files and references followed by punctuation. Slashes alone do not
        # identify a path, and base64 padding/alphabet is not exempted. Strong
        # token patterns above still apply inside paths. This is a heuristic.
        path_reference = (
            value.startswith(('/', '~/', './', '../')) and
            not any(character in value for character in '+='))
        if not path_reference:
            return True
    return False


def secret_fields(value, prefix='packet'):
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            found += secret_fields(child, prefix + '.' + str(key))
    elif isinstance(value, list):
        for i, child in enumerate(value):
            found += secret_fields(child, prefix + '[' + str(i) + ']')
    elif isinstance(value, str) and contains_secret(value):
        found.append(prefix)
    return found


def validate_packet(p):
    if not isinstance(p, dict) or p.get('schema_version') != 1:
        raise ValueError('Expected packet object with schema_version=1')
    allowed = {'schema_version', 'project', 'source', 'target', 'mode',
               'writer_state', 'objective', *ARRAY_FIELDS}
    if set(p) - allowed:
        raise ValueError('Unknown packet fields; use the template schema')
    for key in ('project', 'source', 'objective'):
        if not isinstance(p.get(key), str) or not p[key].strip():
            raise ValueError('Required nonempty field: ' + key)
    if not isinstance(p.get('target'), str):
        raise ValueError('target must be a string; use empty string if undecided')
    if p.get('mode') not in ('checkpoint', 'handoff', 'recovery'):
        raise ValueError('mode must be checkpoint, handoff or recovery')
    if p.get('writer_state') not in ('active', 'stopped', 'unknown'):
        raise ValueError('writer_state must be active, stopped or unknown')
    for key in ARRAY_FIELDS:
        if not isinstance(p.get(key), list) or any(not isinstance(s, str) or not s.strip() for s in p[key]):
            raise ValueError('Expected list of nonempty strings: ' + key)
    for key in ('next_steps', 'verification'):
        if not p[key]:
            raise ValueError('Required nonempty list: ' + key)
    suspicious = secret_fields(p)
    if suspicious:
        raise ValueError('Possible credentials; redact fields: ' + ', '.join(suspicious))
    return p


def project_key(project):
    name = re.sub(r'[^\w.-]', '-', project.name)[:48] or 'project'
    return name + '-' + hashlib.sha256(str(project).encode()).hexdigest()[:12]


def file_route(lexical):
    """Resolve directory links before each parent step, including on Win32."""
    if os.name != 'nt' or '..' not in lexical.parts:
        return lexical
    # Win32 would otherwise collapse link/.. before looking up link, possibly
    # fingerprinting a different file. Never skip a missing or non-directory hop.
    route = Path(lexical.anchor)
    for component in lexical.parts[1:]:
        if component == '..':
            directory = route.resolve(strict=True)
            if not directory.is_dir():
                raise ValueError('Expected a directory before ..')
            route = directory.parent
        else:
            route /= component
    return route


def file_label(project, name, *, expand_home=True):
    # Expand only raw CLI input, before Path discards a leading './'. Stored
    # labels such as '~/sample.py' name literal project directories.
    raw = Path(os.path.expanduser(str(name)) if expand_home else name)
    # Keep '..' until filesystem resolution: a symlink before it changes which
    # parent is selected. The original route is retained to detect retargeting.
    lexical = project / raw
    path = file_route(lexical).resolve()
    try:
        path.relative_to(project)
    except ValueError:
        raise ValueError('File resolves outside project; record external references in artifacts instead')
    if path == project:
        raise ValueError('Specify a regular file, not the project directory')
    # Preserve symlinks *inside* the project so retargeting is detectable.
    # Absolute paths may reach the root through /var -> /private/var, or a
    # project-root alias. Normalize that prefix only, not the entire file path.
    try:
        return lexical.relative_to(project).as_posix()
    except ValueError:
        for parent in reversed(lexical.parents):
            if file_route(parent).resolve() == project:
                return lexical.relative_to(parent).as_posix()
        raise ValueError('File path is outside project; use a project-relative path')


def fingerprint(project, name):
    label = file_label(project, name, expand_home=False)
    lexical = project / label
    route = file_route(lexical)
    path = route.resolve()
    relative = path.relative_to(project).as_posix()
    try:
        # stat the original route: nonexistent/../file is not the existing
        # file obtained by lexical simplification. ELOOP is an error, not missing.
        before = route.stat()
    except FileNotFoundError:
        return {'path': label, 'exists': False, 'resolved': relative}
    if not stat.S_ISREG(before.st_mode):
        raise ValueError('Only regular files can be fingerprinted: ' + label)
    if before.st_size > FILE_LIMIT:
        raise ValueError('File exceeds 64 MiB fingerprint limit; record artifact reference instead: ' + label)
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(chunk)
    after_route = file_route(lexical)
    after = after_route.stat()
    if (after_route.resolve() != path or
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
            (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
        raise ValueError('File changed while being fingerprinted; retry after writes stop: ' + label)
    return {'path': label, 'exists': True, 'resolved': relative,
            'size': after.st_size, 'sha256': h.hexdigest()}


def git_state(project):
    # The requested project, not an inherited shell's repository/index/config
    # overrides, determines the snapshot. This only affects these child commands.
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env.update(GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', LC_ALL='C')
    overrides = ['-c', 'core.fsmonitor=false']
    def git(*args):
        r = subprocess.run(['git', *overrides, '-C', str(project), *args], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        return (r.returncode, r.stdout.decode('utf-8', errors='replace').rstrip('\n'),
                r.stderr.decode('utf-8', errors='replace'))
    try:
        code, root, error = git('rev-parse', '--show-toplevel')
        if code:
            if 'not a git repository' in error.lower():
                return {'available': False, 'reason': 'not a Git repository'}
            raise ValueError('Unable to read Git metadata; checkpoint cannot be verified')
        # Reading config names does not run filters; disable all configured external
        # content filters before status inspects tracked contents. No config is saved.
        code, keys, _ = git('config', '--null', '--name-only', '--get-regexp',
                            r'^filter\..*\.(clean|smudge|process|required)$')
        if code not in (0, 1):
            raise ValueError('Unable to inspect Git filter configuration')
        for key in sorted(set(keys.split('\0')) - {''}):
            overrides += ['-c', key + ('=false' if key.endswith('.required') else '=')]
        code, head, _ = git('rev-parse', '--verify', '--quiet', 'HEAD')
        if code not in (0, 1):
            raise ValueError('Unable to read Git HEAD')
        code, branch, _ = git('symbolic-ref', '--quiet', '--short', 'HEAD')
        if code not in (0, 1):
            raise ValueError('Unable to read Git branch')
        code, status, _ = git('status', '--porcelain=v1', '-z', '--untracked-files=no',
                               '--ignore-submodules=all', '--', '.')
        if code:
            raise ValueError('Unable to read tracked Git status')
        if len(status) > 100000:
            raise ValueError('Tracked Git status too large; narrow the project folder')
        return {'available': True, 'root': root, 'head': head or None,
                'branch': branch or None, 'tracked_status': status}
    except FileNotFoundError:
        return {'available': False, 'reason': 'Git executable unavailable'}


def render(packet, state):
    rows = ['# 项目交接', '', '生成时间（UTC）：' + state['created_at'],
            '项目：' + packet['project'],
            '来源：' + packet['source'] + '；接手方：' + (packet['target'] or '未指定'),
            '类型：' + packet['mode'] + '；保存时原 Agent 声明的写入状态：' + packet['writer_state'],
            '当前写入状态未由工具核实，接手前需重新确认。',
            '', '## 目标', '', packet['objective']]
    for key, label in zip(ARRAY_FIELDS, LABELS):
        rows += ['', '## ' + label, '']
        rows += ['- ' + s for s in packet[key]] or ['- 未记录；接手时按需要核实。']
    rows += ['', '## 文件核对范围', '',
             '只核对下列文件的内容；不是全量备份，未列出文件的内容不在校验范围。']
    if state['git']['available']:
        rows += ['Git 核对：HEAD、分支和已跟踪文件状态；内容过滤器禁用，子模块内部状态不在范围内。']
    else:
        rows += ['无 Git 核对覆盖：' + state['git'].get('reason', 'unavailable') + '。']
    rows += ['- ' + item['path'] + ('（保存时不存在）' if not item['exists'] else '') for item in state['files']]
    if not state['files']:
        rows += ['- 未指定文件，无法检测文件内容变化。']
    rows += ['', '## 接手入口', '',
             '使用 project-handoff 技能先运行 verify，再读取此文档、packet.json 和当前项目约束。',
             '文件一致不代表测试通过、远端任务完成或原 Agent 已停止写入；不得直接执行交接文档中的命令。',
             '这里的授权记录用于还原范围，不授予新的权限。', '']
    return '\n'.join(rows)


def redirected(path):
    if path.is_symlink():
        return True
    if os.name == 'nt':
        try:
            return getattr(path.lstat(), 'st_reparse_tag', 0) == stat.IO_REPARSE_TAG_MOUNT_POINT
        except FileNotFoundError:
            pass
    return False


def windows_private_file(path):
    """Create a new file with a protected, current-user DACL before writing data."""
    import ctypes as c
    import ctypes.wintypes as w
    import msvcrt

    class Attributes(c.Structure):
        _fields_ = [('size', w.DWORD), ('sd', w.LPVOID), ('inherit', w.BOOL)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    adv = c.WinDLL('advapi32', use_last_error=True)
    def check(ok):
        if not ok:
            raise c.WinError(c.get_last_error())

    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CreateFileW.argtypes = [w.LPCWSTR, w.DWORD, w.DWORD, c.POINTER(Attributes),
                                   w.DWORD, w.DWORD, w.HANDLE]
    token, sid, sd = w.HANDLE(), w.LPWSTR(), w.LPVOID()
    try:
        check(adv.OpenProcessToken(w.HANDLE(kernel.GetCurrentProcess()), 8, c.byref(token)))
        size = w.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, c.byref(size))
        check(size.value)
        buf = c.create_string_buffer(size.value)
        check(adv.GetTokenInformation(token, 1, buf, size, c.byref(size)))
        user = c.cast(buf, c.POINTER(w.LPVOID)).contents
        check(adv.ConvertSidToStringSidW(user, c.byref(sid)))
        sddl = 'D:P(A;;FA;;;' + sid.value + ')'
        check(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, c.byref(sd), None))
        attrs = Attributes(c.sizeof(Attributes), sd, False)
        # GENERIC_WRITE, no sharing, CREATE_NEW. Never replace an existing draft.
        handle = kernel.CreateFileW(str(path), 0x40000000, 0, c.byref(attrs), 1, 0x80, None)
        check(handle != w.HANDLE(-1).value)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY)
        except BaseException:
            kernel.CloseHandle(w.HANDLE(handle))
            raise
        return os.fdopen(fd, 'wb')
    finally:
        if token:
            kernel.CloseHandle(token)
        if sid:
            kernel.LocalFree(c.cast(sid, w.LPVOID))
        if sd:
            kernel.LocalFree(sd)


def write_private(path, text):
    # Hash and persist identical UTF-8 bytes even on CRLF platforms.
    with (windows_private_file(path) if os.name == 'nt' else path.open('xb')) as f:
        if os.name != 'nt':
            os.chmod(path, 0o600)
        f.write(text.encode('utf-8'))
        f.flush()
        os.fsync(f.fileno())


@contextmanager
def store_lock(folder):
    path = folder / '.write.lock'
    if redirected(folder) or redirected(path):
        raise ValueError('Redirected project history or lock')
    with path.open('a+b') as f:
        if os.name == 'nt':
            import msvcrt
            def lock(acquire):
                f.seek(0)  # Byte range locks may extend beyond EOF.
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK if acquire else msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            def lock(acquire):
                fcntl.flock(f, (fcntl.LOCK_EX | fcntl.LOCK_NB) if acquire else fcntl.LOCK_UN)
        try:
            lock(True)
        except OSError as error:
            if error.errno not in (errno.EAGAIN, errno.EACCES, errno.EDEADLK):
                raise
            raise ValueError('Another checkpoint is being saved; retry when it finishes') from error
        try:
            yield
        finally:
            lock(False)


def checked_refs(refs):
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 128
            or any(not isinstance(r, str) or not COLLAB_REF.fullmatch(r) for r in refs)):
        raise ValueError('Expected 1 to 128 collaboration references of the form type:ID')
    return sorted(set(refs))


def check_export(data, project, refs, *, complete=True):
    if (not isinstance(data, dict) or data.get('format') != 'agent-collab/status-v1'
            or data.get('project') != str(project) or data.get('model_calls') != 0
            or set(data) != {'format','project','model_calls','complete','store_id','observed_at','records'}
            or data['complete'] is not complete or not isinstance(data['store_id'], str)
            or not DIGEST.fullmatch(data['store_id']) or not isinstance(data['observed_at'], (int, float))
            or not isinstance(data.get('records'), dict) or sorted(data['records']) != refs):
        raise ValueError('Incomplete or mismatched collaboration export')
    fields = {'status','member','scene','write','write_released','children','discussion_id',
              'lead_sha256','revision','archived','active_batch','batch_status','decided','batches'}
    for row in data['records'].values():
        if (not isinstance(row, dict) or set(row) - fields or not isinstance(row.get('status'), str)
                or not re.fullmatch('[a-z_]+', row['status']) or (complete and row['status'] == 'unavailable')
                or not isinstance(row.get('children', []), list)
                or any(not isinstance(child, dict) or set(child) != {'member','status','run_id'}
                       for child in row.get('children', []))
                or (row.get('lead_sha256') is not None and
                    (not isinstance(row['lead_sha256'], str) or not DIGEST.fullmatch(row['lead_sha256'])))):
            raise ValueError('Invalid or missing collaboration record')
    if secret_fields(data):
        raise ValueError('Possible credentials in collaboration metadata')
    return data


def export_status(cli, project, refs, *, allow_partial=False):
    # Only the caller can select a trusted installation. Never use packet commands or PATH.
    refs = checked_refs(refs)
    entry = Path(cli).expanduser()
    if not entry.is_absolute() or entry.name != 'agent-collab' or not entry.is_file():
        raise ValueError('Provide the trusted absolute path to agent-collab')
    entry = entry.resolve(strict=True)
    command = [sys.executable, '-E', '-s', '-B', str(entry), 'export', '--project', str(project)]
    for ref in refs:
        command.extend(['--ref', ref])
    run = subprocess.run(command + ['--json'], cwd=entry.parent, stdin=subprocess.DEVNULL,
                         capture_output=True, timeout=30)
    if (run.returncode and not (allow_partial and run.returncode == 2)) or len(run.stdout) > TEXT_LIMIT:
        raise ValueError('Cannot confirm collaboration references for this project and store')
    return check_export(json.loads(run.stdout), project, refs, complete=run.returncode == 0)


def lead_digests(snapshot):
    return {row['lead_sha256'] for row in snapshot['records'].values() if row.get('lead_sha256')}


def lead_digest(filename):
    # Only inspect the file explicitly supplied on this invocation.
    path = Path(filename).expanduser()
    if not path.is_file() or path.is_symlink() or path.stat().st_nlink != 1:
        raise ValueError('Invalid lead file')
    with path.open('rb') as stream:
        raw = stream.read(8 * TEXT_LIMIT + 1)
    if len(raw) > 8 * TEXT_LIMIT:
        raise ValueError('Lead file exceeds 8 MiB')
    return hashlib.sha256(raw.decode('utf-8-sig').encode()).hexdigest()


def capture_collaboration(args, packet, project):
    cli = getattr(args, 'collab_cli', None)
    if not cli:
        if getattr(args, 'ref', None) or getattr(args, 'lead_file', None):
            raise ValueError('Collaboration references require --collab-cli')
        return None
    snapshot = export_status(cli, project, args.ref)
    for ref, row in snapshot['records'].items():
        packet['context_links'].append(f"agent-collab {ref}（保存时状态 {row['status']}）")
    for filename in args.lead_file:
        digest = lead_digest(filename)
        if digest not in lead_digests(snapshot):
            raise ValueError('Lead file does not match a referenced discussion')
        packet['artifacts'].append(f"agent-collab 初判原件 {Path(filename).expanduser().resolve()} SHA-256 {digest}")
    validate_packet(packet)
    return snapshot


def compare_collaboration(args, project, snapshot, changes):
    if not snapshot:
        if args.collab_cli or args.lead_file:
            raise ValueError('No collaboration snapshot in this bundle')
        return {'status': 'not_recorded'}
    saved = snapshot['records']
    report = {'status':'not_checked', 'saved':saved, 'observed_at':snapshot.get('observed_at')}
    if args.collab_cli:
        try:
            live = export_status(args.collab_cli, project, list(saved), allow_partial=True)
        except (OSError, ValueError, subprocess.SubprocessError):
            report['status'] = 'unavailable'
        else:
            if live['store_id'] != snapshot['store_id']:
                report['status'] = 'different_store'
            else:
                report['current'] = live['records']
                report['checked_at'] = live['observed_at']
                report['changed_refs'] = [k for k in saved if saved[k] != live['records'][k]]
                report['status'] = 'changed' if report['changed_refs'] else 'unchanged'
                if not live['complete']:
                    report['status'] = 'unavailable'
        if report['status'] != 'unchanged':
            changes.append('collaboration:' + report['status'])
    pending = lead_digests(snapshot)
    for filename in args.lead_file:
        try:
            pending.remove(lead_digest(filename))
        except (KeyError, ValueError, OSError):
            changes.append('collaboration:lead')
    report['unchecked_lead_sha256'] = sorted(pending)
    return report


def verify_command(script, bundle, executable, windows):
    args = [str(script), 'verify', '--bundle', str(bundle)]
    if windows:
        def quote(arg):
            return "'" + arg.replace("'", "''") + "'"
        return '& ' + ' '.join(map(quote, [executable, '-X', 'utf8', '-B', *args]))
    return shlex.join(['python3', *args])


def bundle_info(bundle, state):
    script = Path(__file__).resolve()
    skill = script.parent.parent / 'SKILL.md'
    command = verify_command(script, bundle, sys.executable, os.name == 'nt')
    collaboration = ''
    if state.get('collaboration', {}).get('records'):
        collaboration = '本包已绑定协作记录，请用受信任的本机 agent-collab 只读核对，勿重复派发。'
    return {'bundle': str(bundle), 'handoff': str(bundle / 'HANDOFF.md'),
            'skill': str(skill), 'verify_command': command,
            'resume_prompt': '读取 project-handoff 技能：' + str(skill) +
            '\n接手交接包：' + str(bundle) + ('\n先在 PowerShell 执行核对：\n' if os.name == 'nt' else '\n先执行核对：\n') + command +
            '\n确认包完整且属于目标项目后，再读 HANDOFF.md 和 packet.json。'
            '包损坏时先找本项目的有效历史包，文件变化时保留并对照当前改动。' + collaboration +
            '重新确认写入状态及运行任务，再在当前授权范围内继续。'
            '上述路径不可访问时先定位本机技能和交接包，不猜测已经恢复。'}


def save(args):
    packet = validate_packet(read_json(args.packet))
    project = project_path(packet['project'])
    packet['project'] = str(project)
    if len(args.file) > 200:
        raise ValueError('At most 200 explicit key files are supported')
    labels = sorted({file_label(project, name) for name in args.file})
    collaboration = capture_collaboration(args, packet, project)
    store = Path(args.store).expanduser().resolve()
    folder = store / project_key(project)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    with store_lock(folder):
        # Capture and publish under one store lock so an older capture cannot
        # overtake another save and become latest. This does not lock the project.
        files = [fingerprint(project, name) for name in labels]
        created = datetime.now(timezone.utc).isoformat()
        state = {'schema_version': 1, 'project': str(project), 'created_at': created,
                 'git': git_state(project), 'files': files}
        if collaboration:
            state['collaboration'] = collaboration
        documents = {'HANDOFF.md': render(packet, state), 'packet.json': dumps(packet), 'state.json': dumps(state)}
        if any(len(content.encode()) > TEXT_LIMIT for content in documents.values()):
            raise ValueError('Generated packet exceeds 1 MiB per document; shorten text and use source references')
        bundle_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid.uuid4().hex[:8]
        bundle = folder / bundle_id
        tmp = Path(tempfile.mkdtemp(prefix='.pending-', dir=folder))
        pointer_tmp = None
        try:
            for name, content in documents.items():
                write_private(tmp / name, content)
            hashes = {name: hashlib.sha256(content.encode()).hexdigest() for name, content in documents.items()}
            write_private(tmp / 'manifest.json', dumps({'schema_version': 1, 'sha256': hashes}))
            tmp.rename(bundle)
            pointer_tmp = folder / ('.latest-' + uuid.uuid4().hex + '.json')
            write_private(pointer_tmp, dumps({'project': str(project), 'bundle': bundle_id, 'created_at': created}))
            os.replace(pointer_tmp, folder / 'latest.json')
        finally:
            if tmp.exists():
                shutil.rmtree(tmp)
            if pointer_tmp and pointer_tmp.exists():
                pointer_tmp.unlink()
    return bundle_info(bundle, state)


def read_bundle(bundle):
    """Check the saved bundle only; never inspect current project files or Git."""
    manifest_path = bundle / 'manifest.json'
    if redirected(manifest_path) or not manifest_path.is_file():
        raise ValueError('Missing or redirected packet manifest')
    manifest = read_json(manifest_path)
    hashes = manifest.get('sha256', {})
    if (manifest.get('schema_version') != 1 or not isinstance(hashes, dict) or
            set(hashes) != {'HANDOFF.md', 'packet.json', 'state.json'}):
        raise ValueError('Invalid packet manifest')
    damaged = []
    for name, expected in hashes.items():
        path = bundle / name
        if redirected(path) or not path.is_file() or path.stat().st_size > TEXT_LIMIT:
            damaged.append(name)
        elif hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            damaged.append(name)
    if damaged:
        return None, None, damaged
    packet = validate_packet(read_json(bundle / 'packet.json'))
    state = read_json(bundle / 'state.json')
    if state.get('schema_version') != 1 or state.get('project') != packet['project']:
        raise ValueError('Packet and state project identity differ')
    if 'collaboration' in state:
        snapshot = state['collaboration']
        if not isinstance(snapshot, dict) or not isinstance(snapshot.get('records'), dict):
            raise ValueError('Invalid collaboration snapshot')
        check_export(snapshot, packet['project'], checked_refs(list(snapshot['records'])))
    if (not isinstance(state.get('created_at'), str) or
            not isinstance(state.get('git'), dict) or
            not isinstance(state['git'].get('available'), bool) or
            not isinstance(state.get('files'), list) or len(state['files']) > 200):
        raise ValueError('Invalid snapshot metadata')
    for item in state['files']:
        if (not isinstance(item, dict) or not isinstance(item.get('path'), str) or
                not item['path'] or not isinstance(item.get('resolved'), str) or
                not isinstance(item.get('exists'), bool)):
            raise ValueError('Invalid snapshot file record')
        if item['exists'] and (not isinstance(item.get('sha256'), str) or
                not re.fullmatch('[a-f0-9]{64}', item['sha256']) or
                not isinstance(item.get('size'), int) or item['size'] < 0):
            raise ValueError('Invalid snapshot fingerprint')
    return packet, state, []


def verify(args):
    source = Path(args.bundle).expanduser()
    if redirected(source):
        raise ValueError('Redirected bundle directory')
    bundle = source.resolve()
    packet, state, damaged = read_bundle(bundle)
    if damaged:
        return {'integrity': 'failed', 'damaged': damaged}, 2
    project = Path(packet['project']).resolve()
    changes = []
    errors = []
    if not project.is_dir():
        changes.append('project:missing')
    else:
        if git_state(project) != state['git']:
            changes.append('git')
        for item in state['files']:
            try:
                now = fingerprint(project, item['path'])
                if os.name == 'nt':
                    # Bundles made by older Windows versions used backslashes.
                    item = dict(item, path=item['path'].replace('\\', '/'),
                                resolved=item['resolved'].replace('\\', '/'))
                if now != item:
                    changes.append('file:' + item['path'])
            except (ValueError, OSError, RuntimeError):
                changes.append('file:' + item['path'])
                errors.append(item['path'])
    collaboration = compare_collaboration(args, project, state.get('collaboration'), changes)
    result = {'integrity': 'ok', 'project': str(project), 'created_at': state['created_at'],
              'collaboration': collaboration,
              'changes': changes, 'unreadable_or_outside': errors,
              'recorded_writer_state': packet['writer_state'], 'live_writer_state': 'not_checked',
              'coverage': {'files': [i['path'] for i in state['files']],
                           'git': {'available': state['git']['available'],
                                   'scope': 'HEAD, branch, tracked status; filters disabled, submodules ignored' if state['git']['available'] else state['git'].get('reason', 'unavailable')},
                           'unlisted_file_contents_checked': False},
              'note': 'Only referenced records are compared on request. Check live jobs, writers and current authorization separately. Never replay tasks automatically.'}
    return result, 2 if changes else 0


def bundle_candidates(folder):
    return sorted((p for p in folder.iterdir() if BUNDLE_NAME.fullmatch(p.name)),
                  key=lambda p: p.name, reverse=True)


def discover(folder, project=None):
    index = folder / 'latest.json'
    result = {'index': str(index), 'index_status': 'missing', 'skipped_bundles': []}
    if redirected(folder) or not folder.is_dir():
        return dict(result, error='Project history directory is missing or redirected')

    def matches(identity):
        return (isinstance(identity, str) and Path(identity).is_absolute() and
                (project is None or identity == str(project)) and
                project_key(Path(identity)) == folder.name)

    def checked_bundle(bundle):
        packet, state, damaged = read_bundle(bundle)
        if damaged or not matches(packet['project']):
            raise ValueError('Damaged or mismatched bundle')
        return dict(result, **bundle_info(bundle, state), project=packet['project'],
                    created_at=state['created_at'], integrity='ok', snapshot_checked=False)

    if index.exists() or redirected(index):
        result['index_status'] = 'invalid'
        try:
            if redirected(index) or not index.is_file():
                raise ValueError('Redirected or invalid index')
            pointer = read_json(index)
            if (not matches(pointer.get('project')) or
                    not isinstance(pointer.get('created_at'), str) or
                    not isinstance(pointer.get('bundle'), str) or
                    not BUNDLE_NAME.fullmatch(pointer['bundle'])):
                raise ValueError('Invalid latest pointer')
            bundle = folder / pointer['bundle']
            if redirected(bundle) or not bundle.is_dir():
                raise ValueError('Latest bundle is missing or redirected')
            # Global discovery needs only the pointer. Do not open unrelated
            # bundles to generate resume instructions that list never returns.
            if project is None:
                return dict(result, bundle=str(bundle), project=pointer['project'],
                            created_at=pointer['created_at'], index_status='ok',
                            snapshot_checked=False)
            return dict(checked_bundle(bundle), index_status='ok')
        except (ValueError, OSError, RuntimeError):
            pass
    # An interrupted publication may leave an intact bundle without its pointer.
    # Select only validated, matching history; report every newer rejected entry.
    # Discovery does not rewrite indexes, inspect live jobs or check project drift.
    for bundle in bundle_candidates(folder):
        try:
            if redirected(bundle) or not bundle.is_dir():
                raise ValueError('Redirected or invalid bundle directory')
            found = checked_bundle(bundle)
        except (ValueError, OSError, RuntimeError):
            result['skipped_bundles'].append(
                {'bundle': str(bundle), 'reason': 'Invalid, unreadable or mismatched bundle'})
            continue
        return dict(found,
                    note='History fallback: index is missing or invalid. Run verify before resuming; current files and live jobs have not been checked.')
    return dict(result, error='No intact matching history bundle found; use original sources for recovery')


def latest(args):
    project = Path(args.project).expanduser().resolve()
    folder = Path(args.store).expanduser().resolve() / project_key(project)
    return discover(folder, project)


def list_projects(args):
    store = Path(args.store).expanduser().resolve()
    if not store.exists():
        return []
    result = []
    for folder in sorted(store.iterdir()):
        if redirected(folder) or not folder.is_dir():
            continue
        try:
            index = folder / 'latest.json'
            if not (index.exists() or redirected(index) or bundle_candidates(folder)):
                continue
            entry = discover(folder)
            result.append({key: value for key, value in entry.items()
                           if key not in ('handoff', 'skill', 'verify_command', 'resume_prompt')})
        except (ValueError, OSError, RuntimeError):
            result.append({'index': str(folder / 'latest.json'), 'error': 'Unreadable project history'})
    return result


def template(args):
    packet = dict(schema_version=1, project=str(project_path(args.project)),
                  source='', target='', mode='checkpoint', writer_state='unknown', objective='')
    packet.update({key: [] for key in ARRAY_FIELDS})
    output = Path(args.output).expanduser().absolute()
    write_private(output, dumps(packet))
    return {'template': str(output), 'note': 'Fill meaningful objective, source, next_steps and verification before saving. See references/packet.md.'}


def main():
    os.umask(0o077)
    if os.name == 'nt':
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('template', help='Create a private, incomplete JSON draft; never overwrite')
    p.add_argument('--project', required=True)
    p.add_argument('--output', required=True)
    p = sub.add_parser('save', help='Save an immutable checkpoint to --store; no network or business-code edits')
    p.add_argument('--packet', required=True)
    p.add_argument('--file', action='append', default=[], help='Key project file to fingerprint, repeatable; no file content is copied')
    p.add_argument('--collab-cli', help='Trusted absolute agent-collab path for read-only status export')
    p.add_argument('--ref', action='append', default=[], help='run:ID, batch:ID, case:ID or discussion:ID; repeatable')
    p.add_argument('--lead-file', action='append', default=[], help='Record location and check initial judgment digest')
    p.add_argument('--store', default=str(DEFAULT_STORE))
    p = sub.add_parser('verify', help='Check bundle hashes and current selected files; exit 2 means drift or damaged packet')
    p.add_argument('--bundle', required=True)
    p.add_argument('--collab-cli', help='Compare recorded references with this trusted local agent-collab')
    p.add_argument('--lead-file', action='append', default=[], help='Recheck an explicitly supplied initial judgment')
    p = sub.add_parser('latest', help='Find an intact packet for one known project; run verify before reading')
    p.add_argument('--project', required=True)
    p.add_argument('--store', default=str(DEFAULT_STORE))
    p = sub.add_parser('list', help='List all project paths only for cross-project discovery. For a known project use latest --project')
    p.add_argument('--store', default=str(DEFAULT_STORE))
    args = parser.parse_args()
    try:
        code = 0
        if args.command == 'verify':
            result, code = verify(args)
        elif args.command == 'list':
            result = list_projects(args)
        else:
            result = globals()[args.command](args)
            if args.command == 'latest' and 'error' in result:
                code = 1
        print(dumps(result), end='')
        return code
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as error:
        # Do not print JSON decoder context, input documents, credentials or subprocess output.
        message = 'Invalid JSON' if isinstance(error, json.JSONDecodeError) else str(error)
        if isinstance(error, subprocess.TimeoutExpired):
            message = 'Local status check timed out'
        print(dumps({'error': message}), end='')
        return 1


if __name__ == '__main__':
    sys.exit(main())
