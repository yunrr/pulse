"""Run from the repo root: python -B scripts/test_release_workflow.py -v

Requires PyYAML and PowerShell 7 (pwsh). Point TMP/TEMP (and TMPDIR if set)
at a task-owned directory for the temporary PowerShell scripts and fixtures.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / '.github/workflows/release.yml'


class ReleaseWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Keep YAML scalars such as GitHub Actions' `on` as strings.
        cls.workflow = yaml.load(WORKFLOW.read_text(encoding='utf-8'), Loader=yaml.BaseLoader)
        cls.jobs = cls.workflow['jobs']
        cls.build_steps = cls.jobs['build']['steps']
        cls.validate = next(step for step in cls.build_steps
                            if step.get('env', {}).get('RELEASE_REF') == '${{ github.ref }}')
        cls.build = next(step for step in cls.build_steps
                         if './scripts/build_release_ci.ps1' in step.get('run', ''))

    def test_publish_is_only_available_after_a_tag_push_build(self):
        self.assertIn('workflow_dispatch', self.workflow['on'])
        self.assertEqual(self.workflow['on']['push'], {'tags': ['v[0-9]*']})
        self.assertEqual(self.workflow['permissions'], {'contents': 'read'})
        self.assertEqual(set(self.jobs), {'l10n', 'build', 'publish'})
        for job in ('l10n', 'build'):
            self.assertNotIn('if', self.jobs[job])
            self.assertNotIn('permissions', self.jobs[job])
            self.assertNotIn('secrets.', str(self.jobs[job]))
            self.assertNotIn('publish_release.ps1', str(self.jobs[job]))
        publish = self.jobs['publish']
        self.assertEqual(publish['needs'], 'build')
        self.assertEqual(publish['if'],
                         "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')")
        self.assertEqual(publish['permissions'], {'contents': 'write'})
        signing = next(step for step in publish['steps']
                       if step.get('run') == './scripts/publish_release.ps1')
        self.assertEqual(signing['env']['PULSE_UPDATE_PRIVATE_KEY'],
                         '${{ secrets.PULSE_UPDATE_PRIVATE_KEY }}')

    def test_preserves_build_gates_and_artifacts(self):
        build_job = self.jobs['build']
        self.assertEqual(build_job['needs'], 'l10n')
        self.assertEqual(build_job['runs-on'], 'windows-2022')
        self.assertEqual(build_job['timeout-minutes'], '120')
        self.assertEqual(build_job['strategy']['matrix']['channel'], ['windows', 'win81'])
        l10n_commands = {step.get('run') for step in self.jobs['l10n']['steps']}
        self.assertTrue({
            'python tools/l10n/gen_strings.py --check',
            'python tools/l10n/check_service_text.py',
            'python tools/l10n/check_no_pick.py',
        } <= l10n_commands)
        self.assertLess(self.build_steps.index(self.validate), self.build_steps.index(self.build))
        self.assertNotIn('if', self.validate)
        self.assertNotIn('continue-on-error', self.validate)
        uploads = {step['with']['name']: step for step in self.build_steps
                   if step.get('uses', '').startswith('actions/upload-artifact@')}
        suffix = '-${{ matrix.channel }}'
        self.assertEqual(set(uploads), {'native-sdk'} | {
            name + suffix for name in ('installer', 'content-pack', 'ai-pack',
                                       'dialog-pack', 'git-pack', 'diagnostics')
        })
        self.assertEqual(uploads['native-sdk']['if'], "matrix.channel == 'windows'")
        self.assertEqual(uploads['diagnostics' + suffix]['if'], 'always()')

    def run_powershell(self, directory, run_block, **env):
        script = directory / 'step.ps1'
        script.write_text("$ErrorActionPreference = 'Stop'\n" + run_block, encoding='utf-8')
        return subprocess.run(
            ['pwsh', '-NoLogo', '-NoProfile', '-NonInteractive', '-File', str(script)],
            cwd=directory, env={**os.environ, **env}, capture_output=True, text=True,
            encoding='utf-8', timeout=30, check=False,
        )

    def test_build_version_validation_executes_actual_workflow_block(self):
        self.assertEqual(self.validate['shell'], 'pwsh')
        self.assertEqual(self.validate['env']['RELEASE_EVENT'], '${{ github.event_name }}')
        cases = (
            ('workflow_dispatch', 'refs/heads/main', '1.0.3', None),
            ('workflow_dispatch', 'refs/heads/topic/build', '1.0.3', None),
            ('workflow_dispatch', 'refs/tags/v1.0.3', '1.0.3', None),
            ('workflow_dispatch', 'refs/tags/v1.0.2', '1.0.3', None),
            ('push', 'refs/tags/v1.0.3', '1.0.3', None),
            ('push', 'refs/tags/v1.0.2', '1.0.3', 'Push a version tag matching version.txt'),
            ('push', 'refs/tags/V1.0.3', '1.0.3', 'Push a version tag matching version.txt'),
            ('workflow_dispatch', 'refs/heads/main', '1.0', 'version.txt must contain a version'),
            ('push', 'refs/tags/v1.0.3-rc1', '1.0.3-rc1', 'version.txt must contain a version'),
        )
        with tempfile.TemporaryDirectory(prefix='release-version-') as tmp:
            directory = Path(tmp)
            for event, ref, version, error in cases:
                with self.subTest(event=event, ref=ref, version=version):
                    (directory / 'version.txt').write_text(version + '\n', encoding='utf-8')
                    result = self.run_powershell(directory, self.validate['run'],
                                                 RELEASE_EVENT=event, RELEASE_REF=ref)
                    if error is None:
                        self.assertEqual(result.returncode, 0, result.stderr)
                    else:
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn(error, result.stderr)

    def test_full_tests_default_and_only_configured_tag_can_opt_out(self):
        self.assertEqual(self.build['shell'], 'pwsh')
        self.assertEqual(self.build['env']['QUICK_RELEASE_TAG'], '${{ vars.PULSE_QUICK_RELEASE_TAG }}')
        with tempfile.TemporaryDirectory(prefix='release-build-') as tmp:
            directory = Path(tmp)
            (directory / 'scripts').mkdir()
            # Exercise the workflow's own argument wiring without compiling anything.
            (directory / 'scripts/build_release_ci.ps1').write_text(
                'param([string]$Channel, [switch]$SkipTests)\n'
                'Write-Output "${Channel}:$($SkipTests.IsPresent)"\n', encoding='utf-8',
            )
            for ref_type, ref_name, quick_tag, channel, skip in (
                ('branch', 'main', '', 'windows', False),
                ('branch', 'v1.0.3', 'v1.0.3', 'win81', False),
                ('tag', 'v1.0.3', '', 'win81', False),
                ('tag', 'v1.0.3', 'v1.0.3', 'windows', True),
            ):
                with self.subTest(ref_type=ref_type, ref_name=ref_name, quick_tag=quick_tag):
                    run_block = self.build['run'].replace('${{ matrix.channel }}', channel)
                    result = self.run_powershell(directory, run_block, GITHUB_REF_TYPE=ref_type,
                                                 GITHUB_REF_NAME=ref_name, QUICK_RELEASE_TAG=quick_tag)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), f'{channel}:{skip}')


if __name__ == '__main__':
    unittest.main()
