#!/usr/bin/env python3
"""Local regression for untagged src.rpm task diffs."""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)


class ReleaseDiffTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.home() / 'tmp/claude')
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / 'package'
        self.directory.mkdir()
        self.git('init', '-q')
        (self.directory / '.gear').mkdir()
        self.specfile = self.directory / '.gear/package.spec'
        self.commit_spec('alt1')
        self.git('tag', '1-alt1')
        (self.directory / 'fix.patch').write_text('patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Fix test compatibility')
        self.commit_spec('alt1.1')
        self.release = self.git('rev-parse', 'HEAD')
        self.commit_spec('alt2')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.directory), '-c', 'user.name=Test',
            '-c', 'user.email=test@example.org', *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit_spec(self, release):
        self.specfile.write_text(f'Name: package\nVersion: 1\nRelease: {release}\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Update spec')

    def test_src_rpm_uses_matching_release_instead_of_newer_head(self):
        b = board.Board(Path(self.temp.name))
        b.review = lambda: [{'task': 123, 'dirs': [str(self.directory)], 'packages': ['package 1-alt1 -> 1-alt1.1']}]
        b.gita_ls = lambda: ([{'task': 123, 'branch': 'sisyphus', 'subtasks': '[test-only] package=1-alt1.1'}], None)
        status, text = b.diff(123)
        self.assertEqual(status, 200)
        self.assertIn('src.rpm, без тега', text)
        self.assertIn('Fix test compatibility', text)
        self.assertIn('diff --git', text)
        self.assertNotIn('+Release: alt2', text)
        self.assertEqual(b.local_release_commit(str(self.directory), '1-alt1.1'), self.release)

    def test_small_source_commit_is_shown_as_a_patch(self):
        (self.directory / 'source.c').write_text('int main(void) { return 0; }\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Fix the sources directly')
        self.commit_spec('alt3')
        self.git('tag', '1-alt3')
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt3', '1-alt3'))
        self.assertIn('Fix the sources directly (Test)  [исходники, diff ниже]', text)
        self.assertIn('+int main(void)', text)

    def test_small_tarball_import_is_only_listed(self):
        (self.directory / 'source.c').write_text('int main(void) { return 1; }\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'just import https://example.org/p-2.tar.gz to package subdir with rpmgs script')
        self.commit_spec('alt3')
        self.git('tag', '1-alt3')
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt3', '1-alt3'))
        self.assertIn('[импорт исходников или вендоринг', text)
        self.assertNotIn('+int main(void)', text)

    def test_source_commit_in_another_encoding_is_shown(self):
        (self.directory / 'source.c').write_bytes(b'/* \xce\xf2 koi8 */\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Legacy encoding')
        self.commit_spec('alt3')
        self.git('tag', '1-alt3')
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt3', '1-alt3'))
        self.assertIn('koi8 */', text)

    def test_merged_upstream_release_shows_all_alt_changes(self):
        branch = self.git('branch', '--show-current')
        self.git('checkout', '-q', '--orphan', 'upstream')
        self.git('rm', '-rqf', '.')
        (self.directory / 'source.c').write_text('upstream\n')
        self.git('add', 'source.c')
        self.git('commit', '-qm', 'Upstream 2')
        self.git('tag', 'v2')
        self.git('checkout', '-q', '-f', branch)
        (self.directory / 'source.c').write_text('alt change\n')
        self.git('add', 'source.c')
        self.git('commit', '-qm', 'ALT change')
        self.git('merge', '-q', '--allow-unrelated-histories', '-s', 'ours', '-m', 'Merge upstream v2', 'v2')
        self.commit_spec('alt4')
        self.git('tag', '1-alt4')
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt4', '1-alt4'))
        self.assertIn('все изменения ALT относительно v2', text)
        self.assertIn('+alt change', text)
        self.assertNotIn('+Release:', text.split('относительно v2')[1])

    def test_sources_from_upstream_ref_skip_tree_delta(self):
        self.test_merged_upstream_release_shows_all_alt_changes()
        (self.directory / '.gear').mkdir(exist_ok=True)
        (self.directory / '.gear/rules').write_text('tar: @version@:.\n')
        self.git('add', '.gear/rules')
        self.git('commit', '-qm', 'Sources from the upstream tag')
        self.git('tag', '-f', '1-alt4')
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt4', '1-alt4'))
        self.assertNotIn('все изменения ALT относительно', text)

    def test_huge_upstream_delta_shows_only_statistics(self):
        self.test_merged_upstream_release_shows_all_alt_changes()
        with mock.patch.object(board.Board, 'DIFF_MAX_LINES', 0):
            text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', '1-alt4', '1-alt4'))
        delta = text.split('относительно v2')[1]
        self.assertIn('показана только статистика', delta)
        self.assertNotIn('+alt change', delta)

    def test_missing_tag_reports_missing_commit(self):
        text = '\n'.join(board.Board(Path(self.temp.name)).release_diff(str(self.directory), 'package', 'missing', 'missing'))
        self.assertIn('нет коммита missing', text)
        self.assertNotIn('Коммиты релиза · 0', text)
        self.assertEqual(board.Board.local_release_commit(str(self.directory), '9-alt9'), '')

    def test_each_spec_patch_gets_one_preserved_pr_proposal(self):
        from board_patch_proposals import sync_card
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt2\n'
                                 'Url: https://github.com/example/package\nPatch0: fix.patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Declare patch')
        card = {'packages': ['package 1-alt1 -> 1-alt2'], 'dirs': [str(self.directory)]}
        self.assertTrue(sync_card(card))
        self.assertEqual(card['upstream'][0]['patch'], 'fix.patch')
        self.assertEqual(card['upstream'][0]['status'], 'proposed')
        self.assertEqual(card['upstream'][0]['project'], 'https://github.com/example/package')
        card['upstream'][0].update(status='pr', pr='https://github.com/example/package/pull/1')
        self.assertFalse(sync_card(card))
        self.assertEqual(len(card['upstream']), 1)
        self.assertEqual(card['upstream'][0]['status'], 'pr')

    def test_upstream_backport_is_not_proposed(self):
        from board_patch_proposals import sync_card
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt2\nPatch0: fix.patch\nPatch1: alt.patch\n')
        (self.directory / 'fix.patch').write_text('Fix\n\nUpstream-Status: Backport\n'
                                                  'Origin: https://gitlab.com/x/y/-/commit/0123456789abcdef\n')
        (self.directory / 'alt.patch').write_text('ALT paths\n\nUpstream-Status: Inappropriate\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Declare patches')
        card = {'packages': ['package 1-alt1 -> 1-alt2'], 'dirs': [str(self.directory)]}
        self.assertTrue(sync_card(card))
        self.assertEqual(len(card['upstream']), 1)
        self.assertEqual(card['upstream'][0]['by'], 'upstream')
        self.assertEqual(card['upstream'][0]['status'], 'upstream')
        self.assertIn('/commit/0123456789abcdef', card['upstream'][0]['note'])
        self.assertFalse(sync_card(card))

    def test_rework_moves_unsent_proposal_to_the_new_patch(self):
        from board_patch_proposals import sync_card, read_patch
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt2\nPatch0: fix.patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Declare patch')
        card = {'task': 123, 'packages': ['package 1-alt1 -> 1-alt2'], 'dirs': [str(self.directory)]}
        sync_card(card)
        old = card['upstream'][0]['patch_revision']
        (self.directory / 'fix.patch').write_text('reworked patch\n')
        self.specfile.write_text(self.specfile.read_text() + '# reworked\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Rework patch')
        self.assertTrue(sync_card(card))
        self.assertNotEqual(card['upstream'][0]['patch_revision'], old)
        self.assertIn('reworked patch', read_patch(card, 0)[1])
        card['upstream'][0]['pr'] = 'https://github.com/example/package/pull/1'
        (self.directory / 'fix.patch').write_text('after the PR\n')
        self.specfile.write_text(self.specfile.read_text() + '# after the PR\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Change after PR')
        self.assertFalse(sync_card(card))
        self.assertIn('reworked patch', read_patch(card, 0)[1])

    def test_patch_view_uses_recorded_revision_not_worktree_or_new_head(self):
        from board_patch_proposals import sync_card, read_patch
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt2\nPatch0: fix.patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Declare patch')
        card = {'task': 123, 'packages': ['package 1-alt1 -> 1-alt2'], 'dirs': [str(self.directory)]}
        sync_card(card)
        revision = card['upstream'][0]['patch_revision']
        (self.directory / 'fix.patch').write_text('<script>different patch</script>\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Change patch later')
        code, text = read_patch(card, 0)
        self.assertEqual(code, 200)
        self.assertIn(revision, text)
        self.assertTrue(text.endswith('patch\n'))
        self.assertNotIn('different patch', text)
        self.assertEqual(read_patch(card, -1)[0], 404)
        self.assertEqual(read_patch(card, 3)[0], 404)
        card['upstream'][0]['patch'] = '../outside'
        self.assertEqual(read_patch(card, 0)[0], 404)
        card['upstream'][0]['patch'] = 'missing.patch'
        self.assertEqual(read_patch(card, 0)[0], 404)

    def test_patch_generated_by_gear_diff_rule_is_shown(self):
        from board_patch_proposals import sync_card, read_patch
        (self.directory / 'source.c').write_text('old\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Upstream 1')
        self.git('tag', 'v1')
        (self.directory / 'source.c').write_text('new\n')
        (self.directory / '.gear/rules').write_text('tar: v@version@:.\n'
                                                     'diff: v@version@:. . exclude=.gear/** name=@name@-@version@-alt.patch\n')
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt2\nPatch: %name-%version-alt.patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Local change')
        card = {'task': 123, 'packages': ['package 1-alt1 -> 1-alt2'], 'dirs': [str(self.directory)]}
        sync_card(card)
        code, text = read_patch(card, 0)
        self.assertEqual(code, 200)
        self.assertIn('правило .gear/rules', text)
        self.assertIn('+new', text)
        self.assertNotIn('.gear/', text.split('\n\n', 1)[1])
        # the upstream tag kept only in .gear/tags (gear-store-tags), not among the refs
        upstream = self.git('rev-parse', 'v1')
        self.git('tag', '-d', 'v1')
        (self.directory / '.gear/tags').mkdir()
        (self.directory / '.gear/tags/list').write_text('aaaa v1\n')
        (self.directory / '.gear/tags/aaaa').write_text(f'object {upstream}\ntype commit\ntag v1\n')
        self.specfile.write_text('Name: package\nVersion: 1\nRelease: alt3\nPatch: %name-%version-alt.patch\n')
        self.git('add', '.')
        self.git('commit', '-qm', 'Store tags')
        card = {'task': 123, 'packages': ['package 1-alt1 -> 1-alt3'], 'dirs': [str(self.directory)]}
        sync_card(card)
        self.assertIn('+new', read_patch(card, 0)[1])

    def test_patch_api_returns_plain_text(self):
        from unittest.mock import Mock
        handler = object.__new__(board.Handler)
        handler.path = '/api/upstream-patch?task=123&index=0'
        handler.redirect_to_fqdn = lambda: False
        handler.board = Mock()
        handler.board.upstream_patch.return_value = (200, '<script>patch text</script>\n')
        handler.send = Mock()
        handler.do_GET()
        handler.send.assert_called_once_with(200, b'<script>patch text</script>\n', 'text/plain; charset=utf-8')
        handler.send.reset_mock()
        handler.path = '/api/upstream-patch?task=123&index=-1'
        handler.do_GET()
        self.assertEqual(handler.send.call_args.args[0], 400)
        self.assertIn('/api/upstream-patch?task=', board.PAGE)
        self.assertIn('/api/upstream-patch?task=', board.PRS_PAGE)


if __name__ == '__main__':
    unittest.main()
