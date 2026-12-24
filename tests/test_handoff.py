import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import shlex
import shutil
from contextlib import contextmanager
from unittest import mock
import importlib.util

SCRIPT = Path(__file__).resolve().parents[1] / 'scripts/handoff.py'


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / '项目 with spaces'
        self.project.mkdir()
        self.store = self.root / 'store'
        self.code = self.project / 'model.py'
        self.code.write_text('value = 1\n')
        self.packet_path = self.root / 'packet.json'
        self.packet = dict(
            schema_version=1, project=str(self.project), source='codex',
            target='antigravity', mode='handoff', writer_state='stopped',
            objective='修正缺失值处理，保留零值', acceptance=['零值不变'],
            constraints=['不重复提交远程训练'], decisions=['缺失值返回空值'],
            completed=[], in_progress=['model.py 待实现'],
            next_steps=['先查看训练 job-472 状态，再完成实现'],
            verification=['尚未运行测试'], running_jobs=['job-472，远程运行中'],
            artifacts=['model.py：待修改'], open_questions=['历史训练状态待核实'],
            context_links=[])
        self.write_packet()

    def write_packet(self):
        self.packet_path.write_text(json.dumps(self.packet, ensure_ascii=False))

    def call(self, *args, expect=0, env=None):
        r = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, expect, r.stdout + r.stderr)
        self.assertTrue(r.stdout.strip(), 'Tool must return structured JSON, not a traceback: ' + r.stderr)
        return json.loads(r.stdout)

    def save(self, *files):
        args = ['save', '--packet', self.packet_path, '--store', self.store]
        for file in files or ('model.py',):
            args += ['--file', file]
        return self.call(*args)

    def collab_fixture(self):
        self.cli = self.root/'agent-collab'
        self.ref = 'batch:' + 'b'*32
        self.lead = self.root/'lead.txt'
        self.lead.write_text('private opinion')
        self.cli.write_text("""import hashlib, json, os, sys, time
from pathlib import Path
assert sys.argv[1:3] == ['export','--project']
assert sys.argv[4:] == ['--ref','batch:'+'b'*32,'--json']
Path('invoked').touch()
status = os.environ.get('SAMPLE_STATUS','running')
row = dict(status=status, lead_sha256=hashlib.sha256(b'private opinion').hexdigest())
print(json.dumps(dict(format='agent-collab/status-v1',project=sys.argv[3],model_calls=0,
    store_id=os.environ.get('SAMPLE_STORE','a'*64), observed_at=time.time(),
    complete=True, records={sys.argv[5]:row})))
""")
        return ['save','--packet',self.packet_path,'--store',self.store,
                '--collab-cli',self.cli,'--ref',self.ref]

    def test_plain_handoff_omits_collaboration_on_save_lookup_and_recovery(self):
        saved = self.save()
        lookup = ('latest', '--project', self.project, '--store', self.store)
        latest = self.call(*lookup)
        folder = Path(saved['bundle'])
        (folder.parent / 'latest.json').unlink()
        recovered = self.call(*lookup)
        for result in (saved, latest, recovered):
            with self.subTest(result=result.get('index_status', 'save')):
                self.assertEqual(result['bundle'], saved['bundle'])
                self.assertNotIn('agent-collab', result['resume_prompt'])
                self.assertIn(result['verify_command'], result['resume_prompt'])
        self.assertEqual(self.call('verify', '--bundle', folder)['collaboration']['status'], 'not_recorded')

    def test_only_bound_records_enable_collaboration_prompt(self):
        saved = self.call(*self.collab_fixture())
        (self.root / 'invoked').unlink()
        lookup = ('latest', '--project', self.project, '--store', self.store)
        latest = self.call(*lookup)
        (Path(saved['bundle']).parent / 'latest.json').unlink()
        for result in (saved, latest, self.call(*lookup)):
            self.assertIn('agent-collab', result['resume_prompt'])
        # A source citation or a past decision is not a live collaboration binding.
        self.packet['context_links'] = ['agent-collab 评审记录见项目文档']
        self.write_packet()
        plain = self.save()
        self.assertIn(self.packet['context_links'][0], Path(plain['handoff']).read_text())
        self.assertNotIn('agent-collab', self.call(*lookup)['resume_prompt'])
        self.assertFalse((self.root / 'invoked').exists())

    def test_collab_opt_in_offline_and_live(self):
        saved = self.call(*self.collab_fixture(), '--lead-file', self.lead)
        folder = Path(saved['bundle'])
        packet = json.loads((folder/'packet.json').read_text())
        self.assertIn(self.ref, (folder/'HANDOFF.md').read_text())
        self.assertTrue(any(str(self.lead.resolve()) in entry for entry in packet['artifacts']))
        self.assertEqual(packet['schema_version'], 1)
        self.assertNotIn('private opinion', ''.join(f.read_text() for f in folder.iterdir()))
        args = ['verify','--bundle',folder]
        (self.root/'invoked').unlink()
        offline = self.call(*args)
        self.assertEqual(offline['collaboration']['status'], 'not_checked')
        self.assertFalse((self.root/'invoked').exists())
        live = self.call(*args,'--collab-cli',self.cli,'--lead-file',self.lead)
        self.assertEqual(live['collaboration']['status'], 'unchanged')
        self.assertEqual(live['collaboration']['current'][self.ref]['status'], 'running')
        self.assertEqual(live['live_writer_state'], 'not_checked')
        self.lead.write_text('edited')
        self.assertIn('collaboration:lead', self.call(*args,'--lead-file',self.lead,expect=2)['changes'])

    def test_collab_changed_store_missing_and_damaged(self):
        folder = Path(self.call(*self.collab_fixture())['bundle'])
        args = ['verify','--bundle',folder,'--collab-cli',self.cli]
        for fields, expected in [({'SAMPLE_STATUS':'succeeded'},'changed'),
                                 ({'SAMPLE_STORE':'b'*64},'different_store')]:
            live = self.call(*args,env=dict(os.environ,**fields),expect=2)
            self.assertEqual(live['collaboration']['status'],expected)
        self.cli.unlink()
        self.assertEqual(self.call(*args,expect=2)['collaboration']['status'],'unavailable')
        self.assertEqual(self.call('verify','--bundle',folder)['integrity'],'ok')
        (folder/'packet.json').write_text('{}')
        self.assertEqual(self.call(*args,expect=2)['integrity'],'failed')

    def test_collab_ref_requires_trusted_cli_and_valid_id(self):
        args = self.collab_fixture()
        self.call(*args[:-4], '--ref',self.ref,expect=1)
        self.call(*args[:-1], 'run:../escape',expect=1)
        self.assertFalse((self.root/'invoked').exists())
        self.lead.write_text('wrong')
        self.call(*args, '--lead-file',self.lead,expect=1)
        self.assertFalse(self.store.exists())

    def test_collab_missing_reference_preserves_other_live_status(self):
        args = self.collab_fixture()
        other = 'run:' + 'c'*32
        self.cli.write_text("""import json, os, sys, time
refs = sys.argv[5:-1:2]
missing = os.environ.get('MISSING_REF')
print(json.dumps(dict(format='agent-collab/status-v1', project=sys.argv[3], model_calls=0,
    store_id='a'*64, observed_at=time.time(), complete=not missing,
    records={ref:{'status':'unavailable' if ref==missing else 'running'} for ref in refs})))
sys.exit(2 if missing else 0)
""")
        saved = self.call(*args,'--ref',other)
        env = dict(os.environ,MISSING_REF=other)
        self.call(*args,'--ref',other,expect=1,env=env)
        r = self.call('verify','--bundle',saved['bundle'],'--collab-cli',self.cli,expect=2,env=env)
        info = r['collaboration']
        self.assertEqual(info['status'],'unavailable')
        self.assertEqual(info['changed_refs'],[other])
        self.assertEqual(info['current'][self.ref]['status'],'running')
        self.assertEqual(self.call('latest','--project',self.project,'--store',self.store)['bundle'],saved['bundle'])

    def test_collab_rejects_wrong_project_and_extra_data(self):
        args = self.collab_fixture()
        text = self.cli.read_text()
        for old, new in [('project=sys.argv[3]', "project='other'"),
                         ('model_calls=0', 'model_calls=1'),
                         ('dict(status=status', "dict(answer='private raw output',status=status")]:
            with self.subTest(new=new):
                self.cli.write_text(text.replace(old,new))
                self.call(*args,expect=1)
                self.assertFalse(self.store.exists())

    def test_roundtrip_retains_history_and_does_not_change_project(self):
        first = self.save()
        self.assertTrue(Path(first['bundle'], 'HANDOFF.md').is_file())
        check = self.call('verify', '--bundle', first['bundle'])
        self.assertEqual(check['integrity'], 'ok')
        self.assertEqual(check['changes'], [])
        self.assertEqual(check['coverage']['files'], ['model.py'])
        second = self.save()
        self.assertNotEqual(first['bundle'], second['bundle'])
        self.assertTrue(Path(first['bundle']).is_dir())
        latest = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(latest['bundle'], second['bundle'])
        self.assertEqual(list(self.project.iterdir()), [self.code])
        self.assertEqual(self.code.read_text(), 'value = 1\n')
        if os.name != 'nt':
            self.assertEqual(os.stat(first['bundle']).st_mode & 0o777, 0o700)

    def test_detects_modified_deleted_and_previously_missing_files(self):
        saved = self.save('model.py', 'new.py')
        self.code.write_text('value = 2\n')
        (self.project / 'new.py').write_text('new')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(set(r['changes']), {'file:model.py', 'file:new.py'})
        self.code.unlink()
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertIn('file:model.py', r['changes'])

    def test_detects_tampered_packet_before_reading_evidence(self):
        saved = self.save()
        Path(saved['bundle'], 'HANDOFF.md').write_text('All tests passed.')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(r['integrity'], 'failed')
        self.assertIn('HANDOFF.md', r['damaged'])

    def test_secrets_rejected_without_echo_or_advancing_latest(self):
        saved = self.save()
        secret = 'sk-' + 'a' * 45
        self.packet['constraints'] = ['API_KEY=' + secret]
        self.write_packet()
        r = subprocess.run([sys.executable, str(SCRIPT), 'save', '--packet',
                            str(self.packet_path), '--store', str(self.store)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertNotIn(secret, r.stdout + r.stderr)
        self.assertIn('constraints', r.stdout + r.stderr)
        latest = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(latest['bundle'], saved['bundle'])

    def test_outside_symlink_target_is_not_read_or_copied(self):
        outside = self.root / 'outside.txt'
        outside.write_text('private outside project')
        (self.project / 'link.txt').symlink_to(outside)
        r = self.call('save', '--packet', self.packet_path, '--store', self.store,
                      '--file', 'link.txt', expect=1)
        self.assertIn('outside', r['error'])
        self.assertFalse(self.store.exists())

    def test_checkpoint_keeps_active_writer_visible(self):
        self.packet.update(mode='checkpoint', writer_state='active')
        self.write_packet()
        r = self.call('verify', '--bundle', self.save()['bundle'])
        self.assertEqual(r.get('recorded_writer_state'), 'active')
        self.assertEqual(r.get('live_writer_state'), 'not_checked')

    def test_stopped_record_does_not_claim_live_ownership_even_after_drift(self):
        saved = self.save()
        self.code.write_text('value = 99\n')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(r.get('recorded_writer_state'), 'stopped')
        self.assertEqual(r.get('live_writer_state'), 'not_checked')
        self.assertNotIn('source_stopped', r)

    def test_absolute_project_alias_preserves_internal_symlink_tracking(self):
        alias = self.root / 'project-alias'
        alias.symlink_to(self.project, target_is_directory=True)
        (self.project / 'same.py').write_text(self.code.read_text())
        link = self.project / 'current.py'
        link.symlink_to('model.py')
        saved = self.save(alias / 'current.py')
        r = self.call('verify', '--bundle', saved['bundle'])
        self.assertEqual(r['coverage']['files'], ['current.py'])
        link.unlink()
        link.symlink_to('same.py')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(r['changes'], ['file:current.py'])

    def test_absolute_file_and_relative_duplicates_are_one_record(self):
        saved = self.save('model.py', './model.py', self.code)
        r = self.call('verify', '--bundle', saved['bundle'])
        self.assertEqual(r['coverage']['files'], ['model.py'])

    def test_symlink_then_parent_tracks_the_actual_selected_file(self):
        (self.project / 'src/config').mkdir(parents=True)
        (self.project / 'current').symlink_to(Path('src/config'), target_is_directory=True)
        (self.project / 'data.txt').write_text('unselected root file')
        selected = self.project / 'src/data.txt'
        selected.write_text('selected source file')
        saved = self.save('current/../data.txt')
        state = json.loads(Path(saved['bundle'], 'state.json').read_text())
        self.assertEqual(state['files'][0]['resolved'], 'src/data.txt')
        self.call('verify', '--bundle', saved['bundle'])
        selected.write_text('changed selected source file')
        result = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(result['changes'], ['file:current/../data.txt'])

    def test_symlink_parent_retargeting_is_detected_even_with_equal_contents(self):
        for directory in ('a', 'b'):
            (self.project / directory / 'child').mkdir(parents=True)
            (self.project / directory / 'data.txt').write_bytes(b'same')
        link = self.project / 'current'
        link.symlink_to(Path('a/child'), target_is_directory=True)
        saved = self.save('current/../data.txt')
        link.unlink()
        link.symlink_to(Path('b/child'), target_is_directory=True)
        result = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(result['changes'], ['file:current/../data.txt'])

    def test_symlink_then_parent_cannot_hide_an_outside_target(self):
        (self.root / 'outside/child').mkdir(parents=True)
        (self.root / 'outside/data.txt').write_text('outside')
        (self.project / 'data.txt').write_text('inside')
        (self.project / 'current').symlink_to(self.root / 'outside/child', target_is_directory=True)
        result = self.call('save', '--packet', self.packet_path, '--store', self.store,
                           '--file', 'current/../data.txt', expect=1)
        self.assertIn('outside', result['error'])
        self.assertFalse(self.store.exists())

    def test_legacy_windows_backslashes_are_only_separators_on_windows(self):
        target = self.project / 'sub' / 'data.txt'
        target.parent.mkdir()
        target.write_bytes(b'original')
        bundle = Path(self.save('sub/data.txt')['bundle'])
        state = json.loads((bundle / 'state.json').read_bytes())
        state['files'][0].update(path=r'sub\data.txt', resolved=r'sub\data.txt')
        raw = json.dumps(state).encode()
        (bundle / 'state.json').write_bytes(raw)
        manifest = json.loads((bundle / 'manifest.json').read_bytes())
        manifest['sha256']['state.json'] = hashlib.sha256(raw).hexdigest()
        (bundle / 'manifest.json').write_bytes(json.dumps(manifest).encode())
        result = self.call('verify', '--bundle', bundle, expect=0 if os.name == 'nt' else 2)
        self.assertEqual(result['integrity'], 'ok')
        target.write_bytes(b'changed')
        self.call('verify', '--bundle', bundle, expect=2)

    def test_literal_tilde_directories_are_not_home_expanded_again(self):
        for directory in ['~', '~handoff_literal_user']:
            folder = self.project / directory
            folder.mkdir()
            selected = folder / 'sample.py'
            for name in [str(selected), './' + directory + '/sample.py']:
                with self.subTest(name=name):
                    selected.write_text('before')
                    saved = self.save(name)
                    result = self.call('verify', '--bundle', saved['bundle'])
                    self.assertEqual(result['coverage']['files'], [directory + '/sample.py'])
                    selected.write_text('after')
                    self.call('verify', '--bundle', saved['bundle'], expect=2)

    def test_literal_home_paths_are_supported_for_packet_and_file(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            project = Path(temp)
            (project / 'model.py').write_text('value = 1\n')
            self.packet['project'] = str(project)
            packet = project / 'draft.json'
            packet.write_text(json.dumps(self.packet))
            prefix = '~/' + str(project.relative_to(Path.home()))
            saved = self.call('save', '--packet', prefix + '/draft.json',
                              '--file', prefix + '/model.py', '--store', self.store)
            r = self.call('verify', '--bundle', saved['bundle'])
            self.assertEqual(r['coverage']['files'], ['model.py'])

    def test_config_path_references_allowed_but_secret_values_rejected(self):
        self.packet['artifacts'] = [
            'secret: /etc/myapp/credentials.json',
            'API_KEY=~/.config/myapp/credentials.json',
            'password: ./config/credentials.yaml',
        ]
        self.write_packet()
        saved = self.save()
        self.call('verify', '--bundle', saved['bundle'])
        for value in ['x' * 32, 'abc/defghi/jklmnop/qrstuv',
                      '/etc/sk-' + 'a' * 32 + '.json']:
            with self.subTest(value_type=len(value)):
                self.packet['artifacts'] = ['secret=' + value]
                self.write_packet()
                r = self.call('save', '--packet', self.packet_path,
                              '--store', self.store, expect=1)
                self.assertIn('artifacts', r['error'])
                self.assertNotIn(value, r['error'])

    def test_prefixed_credential_assignments_still_rejected(self):
        for name in ['ANTHROPIC_AUTH_TOKEN', 'MY_API_KEY', 'DB_PASSWORD']:
            with self.subTest(name=name):
                value = 'opaque-value-' + 'x' * 24
                self.packet['constraints'] = [name + '=' + value]
                self.write_packet()
                r = self.call('save', '--packet', self.packet_path,
                              '--store', self.store, expect=1)
                self.assertIn('constraints', r['error'])
                self.assertNotIn(value, r['error'])

    def test_configuration_references_allow_punctuation_and_extensionless_files(self):
        for reference in [
                'secret: /etc/myapp/credentials.json.',
                'secret: /etc/myapp/.env.prod.local',
                'password: ~/.aws/credentials',
                'secret: ~/.config/app/db-pass',
                'DB_PASSWORD="./config/local credentials".',
                'secret: /etc/myapp/credentials; managed elsewhere']:
            with self.subTest(reference=reference):
                self.packet['artifacts'] = [reference]
                self.write_packet()
                saved = self.save()
                self.call('verify', '--bundle', saved['bundle'])

    def test_resume_command_runs_from_an_unrelated_working_directory(self):
        self.store = self.root / 'store with spaces'
        saved = self.save()
        self.assertIn('skill', saved)
        self.assertTrue(Path(saved['skill']).is_file())
        if os.name == 'nt':
            args = ['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                    '[Console]::OutputEncoding=[Text.Encoding]::UTF8; ' + saved['verify_command']]
        else:
            args = shlex.split(saved['verify_command'])
        r = subprocess.run(args, cwd=self.root, capture_output=True, encoding='utf-8')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(json.loads(r.stdout)['integrity'], 'ok')

    def test_symlink_loop_is_reported_without_traceback(self):
        (self.project / 'loop').symlink_to('loop')
        r = self.call('save', '--packet', self.packet_path, '--store', self.store,
                      '--file', 'loop', expect=1)
        self.assertIn('error', r)
        saved = self.save()
        self.code.unlink()
        self.code.symlink_to('model.py')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertIn('model.py', r['unreadable_or_outside'])

    def init_repo(self, project):
        def git(*args):
            return subprocess.run(['git', '-C', str(project), *args],
                                  capture_output=True, check=True).stdout.decode().strip()
        git('init', '-q')
        git('add', '.')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'initial')
        return git

    def test_inherited_git_environment_cannot_capture_another_repository(self):
        git = self.init_repo(self.project)
        expected_head = git('rev-parse', 'HEAD')
        other = self.root / 'other'
        other.mkdir()
        (other / 'different.txt').write_text('unrelated repository')
        other_git = self.init_repo(other)
        self.assertNotEqual(expected_head, other_git('rev-parse', 'HEAD'))
        foreign = dict(os.environ, GIT_DIR=str(other / '.git'),
                       GIT_WORK_TREE=str(other), GIT_COMMON_DIR=str(other / '.git'),
                       GIT_INDEX_FILE=str(other / '.git/index'))
        for extra in ({}, {'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': 'core.bare',
                          'GIT_CONFIG_VALUE_0': 'true'}):
            with self.subTest(config=bool(extra)):
                saved = self.call('save', '--packet', self.packet_path,
                                  '--store', self.store, '--file', 'model.py',
                                  env=dict(foreign, **extra))
                state = json.loads(Path(saved['bundle'], 'state.json').read_text())
                self.assertEqual(state['git']['head'], expected_head)
                self.assertEqual(Path(state['git']['root']).resolve(), self.project.resolve())
                self.call('verify', '--bundle', saved['bundle'])

    def test_branch_and_head_changes_detected_with_unchanged_files(self):
        git = self.init_repo(self.project)
        saved = self.save()
        git('checkout', '-qb', 'handoff-test-branch')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(r['changes'], ['git'])
        saved = self.save()
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '--allow-empty', '-qm', 'new head')
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertEqual(r['changes'], ['git'])

    def test_required_fields_are_independently_validated(self):
        for key, value in [('source', ''), ('objective', ''),
                           ('next_steps', []), ('verification', [])]:
            with self.subTest(field=key):
                original = self.packet[key]
                self.packet[key] = value
                self.write_packet()
                r = self.call('save', '--packet', self.packet_path,
                              '--store', self.store, expect=1)
                self.assertIn(key, r['error'])
                self.packet[key] = original

    def test_old_bundle_can_be_verified_when_latest_is_damaged(self):
        first = self.save()
        second = self.save()
        Path(second['bundle'], 'HANDOFF.md').write_text('damaged')
        self.call('verify', '--bundle', second['bundle'], expect=2)
        pointer = Path(second['bundle']).parent / 'latest.json'
        pointer.write_text('invalid JSON')
        result = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(result['bundle'], first['bundle'])
        self.assertEqual(result['index_status'], 'invalid')
        self.assertIn(second['bundle'], [item['bundle'] for item in result['skipped_bundles']])
        self.assertEqual(pointer.read_text(), 'invalid JSON')
        self.call('verify', '--bundle', first['bundle'])
        listed = self.call('list', '--store', self.store)
        self.assertEqual(Path(listed[0]['index']).resolve(), pointer.resolve())
        self.assertEqual(listed[0]['bundle'], first['bundle'])
        self.assertEqual(listed[0]['index_status'], 'invalid')

    def test_missing_index_recovers_latest_intact_bundle_without_rewriting_history(self):
        first = self.save()
        self.code.write_text('value = 2\n')
        second = self.save()
        self.code.write_text('value = 3\n')
        folder = Path(second['bundle']).parent
        pointer = folder / 'latest.json'
        pointer.unlink()
        before = {str(p): p.read_bytes() for p in folder.glob('*/*') if p.is_file()}
        result = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(result['bundle'], second['bundle'])
        self.assertEqual(result['index_status'], 'missing')
        self.assertFalse(result['snapshot_checked'])
        listed = self.call('list', '--store', self.store)
        self.assertEqual(listed[0]['project'], str(self.project.resolve()))
        self.assertEqual(listed[0]['bundle'], second['bundle'])
        self.assertFalse(pointer.exists())
        after = {str(p): p.read_bytes() for p in folder.glob('*/*') if p.is_file()}
        self.assertEqual(after, before)
        self.call('verify', '--bundle', second['bundle'], expect=2)
        self.assertTrue(Path(first['bundle']).is_dir())

    def test_missing_index_with_no_intact_bundle_remains_visible_but_is_not_recovered(self):
        saved = self.save()
        folder = Path(saved['bundle']).parent
        (folder / 'latest.json').unlink()
        Path(saved['bundle'], 'HANDOFF.md').write_text('damaged')
        (folder / '.pending-unpublished').mkdir()
        self.call('latest', '--project', self.project, '--store', self.store, expect=1)
        listed = self.call('list', '--store', self.store)
        self.assertEqual(len(listed), 1)
        self.assertEqual(Path(listed[0]['index']).parent, folder)
        self.assertIn('error', listed[0])
        self.assertNotIn('bundle', listed[0])

    def test_project_lookup_rejects_foreign_bundle_even_with_valid_pointer(self):
        first = self.save()
        latest = self.save()
        other = self.root / 'unrelated-project'
        other.mkdir()
        self.packet['project'] = str(other)
        self.write_packet()
        foreign = self.call(*self.collab_fixture())
        # Keep the original, syntactically valid pointer but swap its target.
        shutil.copytree(foreign['bundle'], latest['bundle'], dirs_exist_ok=True)
        found = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(found['bundle'], first['bundle'])
        self.assertEqual(found['index_status'], 'invalid')
        self.assertEqual(found['skipped_bundles'][0]['bundle'], latest['bundle'])
        self.assertNotIn('unrelated-project', json.dumps(found))
        self.assertNotIn('agent-collab', found['resume_prompt'])

    def test_project_lookup_does_not_offer_damaged_bundle_for_resume(self):
        saved = self.save()
        Path(saved['bundle'], 'HANDOFF.md').write_text('damaged')
        found = self.call('latest', '--project', self.project, '--store', self.store, expect=1)
        self.assertIn('error', found)
        self.assertNotIn('resume_prompt', found)
        self.assertNotIn('handoff', found)

    def test_lookup_rejects_redirected_manifest_but_listing_only_needs_pointer(self):
        saved = self.save()
        manifest = Path(saved['bundle'], 'manifest.json')
        outside = manifest.rename(self.root / 'outside.json')
        manifest.symlink_to(outside)
        listed = self.call('list', '--store', self.store)
        self.assertEqual(listed[0]['bundle'], saved['bundle'])
        self.assertNotIn('resume_prompt', listed[0])
        found = self.call('latest', '--project', self.project, '--store', self.store, expect=1)
        self.assertNotIn('bundle', found)
        self.assertEqual(found['skipped_bundles'][0]['bundle'], saved['bundle'])

    def test_history_fallback_skips_foreign_bundles_and_directory_symlinks(self):
        saved = self.save()
        folder = Path(saved['bundle']).parent
        (folder / 'latest.json').unlink()
        other = self.root / 'different project'
        other.mkdir()
        (other / 'model.py').write_text('other')
        self.packet['project'] = str(other)
        self.write_packet()
        foreign = self.save()
        copied = folder / '20990101T000000000000Z-11111111'
        shutil.copytree(foreign['bundle'], copied)
        redirected = folder / '20990101T000000000000Z-22222222'
        redirected.symlink_to(saved['bundle'], target_is_directory=True)
        result = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(result['bundle'], saved['bundle'])
        self.assertEqual({item['bundle'] for item in result['skipped_bundles']},
                         {str(copied), str(redirected)})

    def test_missing_project_is_drift_and_latest_remains_findable(self):
        saved = self.save()
        shutil.rmtree(self.project)
        r = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertIn('project:missing', r['changes'])
        self.assertEqual(self.call('latest', '--project', self.project,
                                  '--store', self.store)['bundle'], saved['bundle'])

    def test_capture_observes_state_after_store_lock_is_acquired(self):
        spec = importlib.util.spec_from_file_location('handoff_lock_test', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        original_lock = module.store_lock
        @contextmanager
        def edit_before_acquiring(folder):
            self.code.write_text('value = 2\n')
            with original_lock(folder):
                yield
        args = type('Args', (), {'packet': self.packet_path,
                                'store': self.store, 'file': ['model.py']})()
        with mock.patch.object(module, 'store_lock', edit_before_acquiring):
            saved = module.save(args)
        self.call('verify', '--bundle', saved['bundle'])

    def test_template_requires_meaningful_objective_and_next_step(self):
        dst = self.root / 'draft.json'
        self.call('template', '--project', self.project, '--output', dst)
        self.call('save', '--packet', dst, '--store', self.store, expect=1)
        self.assertFalse(self.store.exists())

    def test_git_head_or_tracked_status_change_is_reported(self):
        def git(*args):
            return subprocess.run(['git', '-C', str(self.project), *args],
                                  capture_output=True, check=True)
        git('init', '-q')
        git('add', 'model.py')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'initial')
        saved = self.save()
        self.code.write_text('value = 2\n')
        result = self.call('verify', '--bundle', saved['bundle'], expect=2)
        self.assertIn('git', result['changes'])
        self.assertIn('file:model.py', result['changes'])

    def test_generated_documents_must_fit_read_limits(self):
        # The input fits the reader limit, but rendering and indentation add bytes.
        self.packet['objective'] = ''
        overhead = len(json.dumps(self.packet, ensure_ascii=False).encode())
        self.packet['objective'] = 'x' * (1024 * 1024 - overhead - 8)
        self.write_packet()
        self.assertLess(self.packet_path.stat().st_size, 1024 * 1024)
        self.call('save', '--packet', self.packet_path, '--store', self.store, expect=1)
        self.assertEqual(list(self.store.glob('*/latest.json')), [])
        self.assertEqual(list(self.store.glob('*/20*')), [])

    def test_malformed_manifest_is_a_structured_error(self):
        saved = self.save()
        Path(saved['bundle'], 'manifest.json').write_text('[]')
        result = self.call('verify', '--bundle', saved['bundle'], expect=1)
        self.assertIn('error', result)

    def test_git_read_failure_is_not_equivalent_to_no_repository(self):
        spec = importlib.util.spec_from_file_location('handoff_test_module', SCRIPT)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        error = subprocess.CompletedProcess([], 128, b'', b'fatal: cannot read repository metadata')
        with mock.patch.object(module.subprocess, 'run', return_value=error):
            with self.assertRaises(ValueError):
                module.git_state(self.project)

    def test_no_git_coverage_is_explicit(self):
        saved = self.save()
        result = self.call('verify', '--bundle', saved['bundle'])
        self.assertIsInstance(result['coverage']['git'], dict)
        self.assertFalse(result['coverage']['git']['available'])

    def test_invalid_latest_pointer_recovers_without_repairing_the_pointer(self):
        saved = self.save()
        pointer = Path(saved['bundle']).parent / 'latest.json'
        data = json.loads(pointer.read_text())
        data['bundle'] = 42
        pointer.write_text(json.dumps(data))
        result = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(result['bundle'], saved['bundle'])
        self.assertEqual(result['index_status'], 'invalid')
        self.assertEqual(json.loads(pointer.read_text())['bundle'], 42)

    def test_missing_pointer_target_falls_back_to_existing_history(self):
        saved = self.save()
        pointer = Path(saved['bundle']).parent / 'latest.json'
        data = json.loads(pointer.read_text())
        data['bundle'] = '20990101T000000000000Z-11111111'
        pointer.write_text(json.dumps(data))
        result = self.call('latest', '--project', self.project, '--store', self.store)
        self.assertEqual(result['bundle'], saved['bundle'])
        self.assertEqual(result['index_status'], 'invalid')

    def test_git_filters_are_not_needed_for_metadata_snapshot(self):
        def git(*args):
            return subprocess.run(['git', '-C', str(self.project), *args],
                                  capture_output=True, check=True)
        git('init', '-q')
        git('add', 'model.py')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
            '-c', 'commit.gpgsign=false', 'commit', '-qm', 'initial')
        (self.project / '.gitattributes').write_text('*.py filter=handoff-test\n')
        git('config', 'filter.handoff-test.clean', 'handoff-test-nonexistent-filter')
        git('config', 'filter.handoff-test.required', 'true')
        self.code.write_text('value = 2\n')
        saved = self.save()
        self.call('verify', '--bundle', saved['bundle'])


if __name__ == '__main__':
    unittest.main()
