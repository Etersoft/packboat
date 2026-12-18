#!/usr/bin/env python3
"""Offline route and browser checks: python3 tests/test-board-navigation.py.

Browser checks need selenium, chromium and chromedriver; otherwise they are skipped.
The local fixture serves the real handlers/pages without accessing board state.
"""
from packboat_tests import BIN  # noqa: F401,E402 - bin/ on sys.path
from collections import Counter
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
import settings
import importlib.util
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

spec = importlib.util.spec_from_file_location('board', BIN.joinpath('review-board.py'))
board = importlib.util.module_from_spec(spec)
spec.loader.exec_module(board)

try:
    from selenium import webdriver
    from selenium.webdriver.chrome.service import Service
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support.ui import Select, WebDriverWait
except ImportError:
    webdriver = None


class FixtureHandler(board.Handler):
    visits = Counter()
    quota_fixture = []
    agents_fixture = []
    activity_fixture = {'jobs': [], 'live': {}}
    delayed_work = None
    review_fixture = []

    def do_GET(self):
        path = urlsplit(self.path).path
        self.visits[path] += 1
        if self.delayed_work and path in ('/api/events', '/api/work-activity'):
            self.delayed_work.wait(10)
        fixtures = {
            '/api/state': dict(review=self.review_fixture, other=[], committed=[], decisions=[],
                               allowed={}, updated='fixture', build='fixture'),
            '/api/queue': {'groups': [{'status': 'ready', 'items': [
                dict(name='sample-package', current='1', target='2', status='ready')]}]},
            '/api/my-bugs': {'bugs': [dict(id=42, component='sample-package',
                                          summary='Sample failure', status='NEW')],
                             'requested': {}, 'review': {}, 'maintainer': 'test'},
            '/api/work': {'work': []},
            '/api/agents': self.agents_fixture,
            '/api/work-activity': self.activity_fixture,
            '/api/events': {'events': []},
            '/api/watch': {'watching': True, 'agent': 'test', 'dispatcher': {
                'running': True, 'status': 'running', 'heartbeat_fresh': True,
                'queue_health': {'paused': True, 'reason': 'Hasher: group <100> mismatch',
                                 'decision_id': 'queue-health-fixture'}}},
            '/api/quota': {'quotas': self.quota_fixture, 'tmpdir': {'path': '/tmp/fixture', 'level': 'low',
                           'free_gib': 10.9, 'total_gib': 100, 'minimum_gib': 20}},
            # Navigation preferences also work when privileged actions are disabled.
            '/api/whoami': {'kerberos': True, 'authenticated': False, 'allowed': False},
        }
        if path == '/api/review-card':
            task = int(parse_qs(urlsplit(self.path).query)['task'][0])
            self.visits[f'/api/review-card:{task}'] += 1
            card = next(t for t in self.review_fixture if t['task'] == task)
            return self.send(200, dict(card, lazy=False, commit_blockers=[]))
        if path.startswith('/api/'):
            return self.send(200, fixtures.get(path, {}))
        if path == '/head-only':
            # Execute the real shared head without any body navigation script.
            return self.send(200, (board.PAGE.split('</head>')[0] + '</head><body></body></html>').encode(),
                             'text/html; charset=utf-8')
        return super().do_GET()


class NavigationParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and 'tab' in attrs.get('class', '').split():
            self.links.append(attrs)


class TaskReturnSnapshot(unittest.TestCase):
    def test_review_includes_each_open_task_once(self):
        rows = [dict(task=i, state=state, subtasks=f'pkg{i}.git=1')
                for i, state in enumerate(['TESTED', 'EPERM', 'BUILDING', 'NEW', 'TESTED',
                                           'POSTPONED', 'DONE', 'DELETED'])]
        original = dict(task=0, live=rows[0])
        cards = board.include_open_tasks([original], rows, [{'task': 1}], {2: 'BUILDING'}, {4}, {5: 1})
        self.assertEqual([c['task'] for c in cards], [5, 4, 3, 2, 1, 0])
        self.assertIs(cards[-1], original)
        for card in cards[:-1]:
            self.assertTrue(card['commit_blockers'])
            self.assertEqual(card['packages'], [f"pkg{card['task']}"])

    def test_snapshot_preserves_blockers_and_fresh_mutation_check(self):
        with tempfile.TemporaryDirectory(dir=settings.tmp_dir()) as tmp:
            root = Path(tmp)
            (root / 'review-board.json').write_text('{"tasks": []}\n')
            (root / 'review-events.jsonl').write_text('')
            import board_ledger
            with board_ledger.ledger(root) as tx:  # an empty job ledger
                tx.set_meta('seq', 0)
            instance = board.Board(root)
            row = dict(task=42, state='FAILED', subtasks='sample=1')
            snapshot = instance.task_return_context()
            self.assertEqual(instance.task_return_options(row, snapshot)['reason'], '')
            from ledger_fixture import seed
            seed(root, queue=[{'id': 'new', 'packages': ['sample']}])
            self.assertEqual(instance.task_return_options(row, snapshot)['reason'], '')
            self.assertIn('уже находится', instance.task_return_options(row)['reason'])
            (root / 'jobs.json').write_text('{bad\n')
            self.assertEqual(instance.task_return_options(row)['reason'], 'Не удалось проверить текущую обработку')


class BoardNavigation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = 'http://127.0.0.1:' + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def test_all_navigation_routes(self):
        for path, label, _ in board.NAV_TABS:
            with self.subTest(path=path), urlopen(self.url + path) as response:
                self.assertEqual(response.status, 200)
                html = response.read().decode()
                parser = NavigationParser()
                parser.feed(html)
                self.assertEqual([a['href'] for a in parser.links],
                                 [p for p, _, _ in board.NAV_TABS])
                active = [a for a in parser.links if a.get('aria-current') == 'page']
                self.assertEqual([(a['href'], a['aria-label']) for a in active], [(path, label)])
                self.assertNotIn('@@NAV', html)
                for link in parser.links:
                    self.assertTrue(link['aria-label'])
                    self.assertTrue(link['title'])
                if path in ('/updates', '/bugs'):
                    self.assertIn(f'data-view="{path[1:]}"', html)
                    self.assertIn('<title>Packboat · ' + label + '</title>', html)


@unittest.skipUnless(webdriver and shutil.which('chromium') and shutil.which('chromedriver'),
                     'selenium, chromium and chromedriver are needed for browser checks')
class BrowserNavigation(BoardNavigation):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        temp_root = settings.tmp_dir()
        temp_root.mkdir(parents=True, exist_ok=True)
        cls.profile = tempfile.TemporaryDirectory(prefix='board-navigation-', dir=temp_root)
        options = webdriver.ChromeOptions()
        options.binary_location = shutil.which('chromium')
        for arg in ('--headless=new', '--no-sandbox', '--disable-dev-shm-usage',
                    '--no-proxy-server', '--user-data-dir=' + cls.profile.name):
            options.add_argument(arg)
        options.set_capability('goog:loggingPrefs', {'browser': 'ALL'})
        try:
            cls.browser = webdriver.Chrome(service=Service(shutil.which('chromedriver')), options=options)
        except Exception:
            cls.profile.cleanup()
            super().tearDownClass()
            raise
        cls.wait = WebDriverWait(cls.browser, 5)

    @classmethod
    def tearDownClass(cls):
        cls.browser.quit()
        cls.profile.cleanup()
        super().tearDownClass()

    def setUp(self):
        self.browser.execute_cdp_cmd('Emulation.clearDeviceMetricsOverride', {})
        self.browser.set_window_size(1280, 900)
        self.browser.get(self.url)
        self.browser.execute_script('localStorage.clear()')
        self.browser.refresh()
        self.wait.until(lambda b: b.execute_script('return !!document.documentElement.dataset.navMode'))
        self.wait.until(lambda b: b.execute_script("return LASTS?.build==='fixture'&&!WORK_REQUESTS.size"))
        self.browser.get_log('browser')

    def tearDown(self):
        errors = [entry['message'] for entry in self.browser.get_log('browser')
                  if entry['level'] == 'SEVERE']
        self.assertEqual(errors, [], '\n'.join(errors))

    def test_work_renders_before_events_and_activity(self):
        release = threading.Event()
        FixtureHandler.delayed_work = release
        FixtureHandler.agents_fixture = [dict(id='active', packages=['sample-package'], description='Build',
                                              started='2026-10-24T06:00:00Z', executor='codex-cli')]
        self.addCleanup(setattr, FixtureHandler, 'delayed_work', None)
        self.addCleanup(setattr, FixtureHandler, 'agents_fixture', [])
        self.addCleanup(release.set)
        self.browser.refresh()
        self.wait.until(lambda b: 'sample-package' in b.find_element(By.ID, 'work').text)
        self.assertTrue(self.js("""return WORK_REQUESTS.has('/api/work-activity')
            && WORK_REQUESTS.has('/api/events?status=pending&limit=500&compact=1')"""))

    def test_review_checks_load_when_cards_enter_view(self):
        first, last = 440001, 440040
        FixtureHandler.review_fixture = [
            dict(task=task, packages=[f'sample-{task}'], live={'state': 'TESTED'},
                 lazy=True, commit_blockers=['wait'])
            for task in range(first, last + 1)
        ]
        self.addCleanup(setattr, FixtureHandler, 'review_fixture', [])
        self.browser.get(self.url + '/review')
        self.wait.until(lambda b: b.find_element(By.ID, f'card-{first}'))
        self.wait.until(lambda b: FixtureHandler.visits[f'/api/review-card:{first}'])
        self.assertEqual(FixtureHandler.visits[f'/api/review-card:{last}'], 0)
        self.js(f"document.getElementById('card-{last}').scrollIntoView()")
        self.wait.until(lambda b: FixtureHandler.visits[f'/api/review-card:{last}'])

    def test_live_work_keeps_details_open_and_sums_all_attempts(self):
        FixtureHandler.agents_fixture = [dict(id='active', packages=['sample-package'], description='Build',
                                              started='2026-10-24T06:00:00Z', executor='codex-cli')]
        job = lambda ident, i, o: dict(id=ident, packages=['sample-package'], cli_calls=1, started='2026-10-24T06:00:00Z',
                usage=dict(input_tokens=i, cached_input_tokens=10, output_tokens=o))
        FixtureHandler.activity_fixture = {
            'jobs': [job('build', 100, 10), job('review', 200, 20)],
            'live': {'active': dict(stage='Сборка в hasher', updated_at='2026-10-24T06:00:00Z',
                last_action=None, actions=[dict(id='one', label='Сборка в hasher', status='running', exit_code=None)])}}
        self.addCleanup(setattr, FixtureHandler, 'agents_fixture', [])
        self.addCleanup(setattr, FixtureHandler, 'activity_fixture', {'jobs': [], 'live': {}})
        self.browser.refresh()
        self.wait.until(lambda b: 'Сборка в hasher' in b.find_element(By.CSS_SELECTOR, '.work-stage').text)
        self.assertIn('вход 300 · без кэша 280 · выход 30', self.node('.work-tokens').text)
        self.node('.work-activity summary').click()
        self.wait.until(lambda b: b.find_element(By.CSS_SELECTOR, '.work-activity details').get_attribute('open'))
        FixtureHandler.activity_fixture['live']['active'].update(stage='Проверка пакета', actions=[
            dict(id='one', label='Сборка в hasher', status='completed', exit_code=0, detail='echo <script>bad()</script>'),
            dict(id='two', label='Проверка пакета', status='running', exit_code=None)])
        self.js('loadWorkActivity()')
        self.wait.until(lambda b: 'Проверка пакета' in b.execute_script("return document.querySelector('.work-stage')?.textContent || ''"))
        self.assertTrue(self.node('.work-activity details').get_attribute('open'))
        self.assertEqual(len(self.browser.find_elements(By.CSS_SELECTOR, '.work-timeline li')), 3)
        self.assertIn('Запусков CLI: 2', self.node('.work-cli-count').text)
        self.assertIn('Запуск CLI', self.node('.work-timeline .work-cli').text)
        self.assertIn('<script>', self.node('.work-action-detail').text)
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, '.work-timeline script'))
        self.assertIn('вход 300 · без кэша 280 · выход 30', self.node('.work-tokens').text)  # refresh never adds the same spend again
        FixtureHandler.activity_fixture['jobs'].append(job('retry', 50, 5))
        self.js('loadWorkActivity()')
        self.wait.until(lambda b: 'вход 350 · без кэша 320 · выход 35' in b.execute_script("return document.querySelector('.work-tokens')?.textContent || ''"))
        FixtureHandler.activity_fixture['jobs'].append(dict(id='not-reported', packages=['sample-package'], usage={}))
        self.js('loadWorkActivity()')
        self.wait.until(lambda b: 'без полного расхода: 1' in b.execute_script("return document.querySelector('.work-tokens')?.textContent || ''"))
        self.assertIn('≥', self.node('.work-tokens').text)

    def test_home_quota_table_stays_visible_below_warning_threshold(self):
        selector = '.quotabox[data-compact] table.quota'
        self.wait.until(lambda b: 'Нет данных о квотах' in self.node(selector).text)
        self.addCleanup(setattr, FixtureHandler, 'quota_fixture', [])
        FixtureHandler.quota_fixture = [
            dict(host=host, what=host, level='ok', space_mb=1024, quota_mb=4096, limit_mb=5120,
                 files=100, files_quota=200) for host in ('gitery', 'gyle')]
        self.js('loadQuota()')
        self.wait.until(lambda b: self.node(selector).text.count('в норме') == 2)
        self.assertTrue(self.node(selector).is_displayed())
        for host in ('gitery', 'gyle'):
            self.assertIn(host, self.node(selector).text)
        headers = self.browser.find_elements(By.CSS_SELECTOR, selector+' th')
        self.assertEqual(len(headers), 6)
        self.assertEqual(headers[2].text, 'Свободно')
        self.assertEqual(self.node(selector+' tbody td:nth-child(3)').text, '3.0 ГБ')
        FixtureHandler.quota_fixture[1].update(level='near', space_mb=3800)
        self.js('loadQuota()')
        self.wait.until(lambda b: 'почти квота' in self.node(selector).text)
        self.assertIn('gyle', self.node(selector+' tr.warn').text)
        FixtureHandler.quota_fixture[1].update(level='over', space_mb=4608)
        self.js('loadQuota()')
        self.wait.until(lambda b: 'сверх квоты' in self.node(selector).text)
        self.assertEqual(self.node(selector+' tr.alarm td:nth-child(3)').text, '−0.5 ГБ')

    def test_tmp_space_without_remote_quota_and_status_changes(self):
        self.wait.until(lambda b: b.find_element(By.ID, 'tmp-space').is_displayed())
        self.assertFalse(self.browser.find_elements(By.ID, 'tmpbar'))
        self.assertTrue(self.js("return document.querySelector('#tmp-space').previousElementSibling.classList.contains('quotabox')"))
        self.assertIn('10.9 ГиБ', self.node('#tmp-space').text)
        self.assertIn('alarm', self.node('.tmp-space').get_attribute('class'))
        self.assertIn('минимум 20.0 ГиБ', self.node('.tmp-space').text)
        self.js("renderTmpSpace({path:'/tmp/<script>',level:'ok',free_gib:25,total_gib:100,minimum_gib:20})")
        self.assertIn('25.0 ГиБ', self.node('#tmp-space').text)
        self.assertNotIn('alarm', self.node('.tmp-space').get_attribute('class'))
        self.js("renderTmpSpace({path:'/tmp/<script>',level:'unknown',error:'<script>bad</script>'})")
        self.assertIn('Нет данных', self.node('#tmp-space').text)
        self.assertIn('<script>', self.node('.tmp-space').text)
        self.assertFalse(self.browser.find_elements(By.CSS_SELECTOR, '.tmp-space script'))

    def node(self, selector):
        return self.browser.find_element(By.CSS_SELECTOR, selector)

    def js(self, code):
        return self.browser.execute_script(code)

    def configure(self, mode, size=None):
        self.node('#nav-preferences').click()
        Select(self.node('#nav-mode')).select_by_value(mode)
        if size:
            Select(self.node('#nav-size')).select_by_value(size)
        self.node('#nav-settings button').click()
        self.assertFalse(self.node('#nav-settings').is_displayed())

    def test_settings_visible_entry_and_saved_appearance(self):
        # Discover settings as a user does, by visible text rather than a known ID.
        for mode, size in (('right', 'icons'), ('overlay', 'labels'), ('left', 'labels')):
            entry = self.browser.find_element(By.XPATH, '//button[normalize-space()="Настройки"]')
            self.assertTrue(entry.is_displayed())
            entry.click()
            self.assertEqual(self.node('#nav-settings h2').text, 'Настройки')
            self.assertEqual(self.node('#nav-settings h3').text, 'Внешний вид')
            fields = {label.text.splitlines()[0]: label.find_element(By.TAG_NAME, 'select')
                      for label in self.browser.find_elements(By.CSS_SELECTOR, '#nav-settings label')}
            self.assertEqual(set(fields), {'Боковое меню', 'Названия пунктов меню'})
            Select(fields['Боковое меню']).select_by_value(mode)
            Select(fields['Названия пунктов меню']).select_by_value(size)
            self.node('#nav-settings button').click()
            self.assertEqual(self.js('return document.activeElement.id'), 'nav-preferences')
            self.browser.refresh()
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), mode)
            self.assertEqual(self.js('return document.documentElement.dataset.navSize'), size)
            self.node('#nav-preferences').click()
            self.assertEqual(Select(self.node('#nav-mode')).first_selected_option.get_attribute('value'), mode)
            self.assertEqual(Select(self.node('#nav-size')).first_selected_option.get_attribute('value'), size)
            self.node('#nav-settings button').click()
        self.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                     dict(width=390, height=844, deviceScaleFactor=1, mobile=True))
        self.assertEqual(self.node('#nav-preferences').text, 'Настройки')
        self.node('#nav-preferences').click()
        self.assertTrue(self.node('#nav-settings h3').is_displayed())
        self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))

    def test_home_and_dedicated_pages(self):
        self.wait.until(lambda b: 'Очередь на паузе — требуется решение' in self.node('#watch').text)
        banner = self.node('#queue-pause')
        self.assertTrue(banner.is_displayed())
        self.assertIn('Hasher: group <100> mismatch', banner.text)
        self.assertEqual(banner.value_of_css_property('background-color'), 'rgba(165, 29, 45, 1)')
        self.assertEqual(self.node('#queue-pause-decision').get_attribute('href'),
                         self.url + '/#decision-queue-health-fixture')
        self.assertIn('alarm', self.node('#watch').get_attribute('class'))
        self.assertLess(banner.rect['y'], self.node('#work').rect['y'])
        self.js("""const originalFetch=window.fetch;
            window.fetch=(url,...args)=>url==='/api/watch'
                ?Promise.resolve({ok:true,json:async()=>({dispatcher:{queue_health:{paused:false}}})})
                :originalFetch(url,...args);
            loadWatch();""")
        self.wait.until(lambda b: not self.node('#queue-pause').is_displayed())
        self.assertFalse(self.node('#queue').is_displayed())
        self.assertFalse(self.node('#mybugs').is_displayed())
        self.assertTrue(self.node('#center').is_displayed())
        for route, block, rows, search in (
                ('/updates', '#queue', '#qlist', '#qf'),
                ('/bugs', '#mybugs', '#blist', '#bf')):
            self.node(f'.tab[href="{route}"]').click()
            self.wait.until(lambda b: 'sample-package' in self.node(rows).text)
            self.assertTrue(self.node(block).is_displayed())
            self.assertFalse(self.node('#center').is_displayed())
            self.node(search).send_keys('absent-package')
            self.assertIn('ничего не найдено', self.node(rows).text)
            self.node(search).clear()
            self.node(search).send_keys('sample')
            self.assertIn('sample-package', self.node(rows).text)
            self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))

    def test_sidebar_size_and_persistence(self):
        self.assertFalse(self.node('#nav-toggle').is_displayed())
        self.assertEqual(self.node('#nav-menu').get_attribute('role'), 'complementary')
        self.assertFalse(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Свернуть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Свернуть меню')
        self.assertEqual(self.node('#nav-collapse path').get_attribute('d'), 'm10 6-6 6 6 6m10-12-6 6 6 6')
        self.assertTrue(self.js('const b=document.querySelector("#nav-collapse").getBoundingClientRect(),h=document.querySelector(".nav-heading").getBoundingClientRect();return Math.abs(b.right-h.right)<1'))
        self.node('#nav-collapse').click()
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Развернуть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Развернуть меню')
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('#nav-collapse').get_attribute('aria-expanded'), 'false')
        self.assertLess(self.node('#nav-menu').rect['width'], 100)
        self.node('.tab[href="/events"]').click()
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('.tab[aria-current="page"]').get_attribute('aria-label'), 'Журнал событий доски')
        self.assertTrue(self.js('const a=document.querySelector(".tab[aria-current]").getBoundingClientRect(),n=document.querySelector("#nav-menu .tabs").getBoundingClientRect();return a.top >= n.top && a.bottom <= n.bottom'))
        self.node('#nav-collapse').click()
        self.assertTrue(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(json.loads(self.js('return localStorage.rbNavigation'))['size'], 'labels')

    def test_pin_edges_and_full_width_toolbar(self):
        for edge in ('right', 'left'):
            self.node('#nav-pin-' + edge).click()
            self.assertTrue(self.js('const b=document.querySelector("#nav-collapse").getBoundingClientRect(),h=document.querySelector(".nav-heading").getBoundingClientRect();return Math.abs(b.right-h.right)<1'))
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), edge)
            self.assertFalse(self.node('#nav-toggle').is_displayed())
            menu, toolbar = self.node('#nav-menu').rect, self.node('.topbar').rect
            self.assertEqual(toolbar['x'], 0)
            self.assertEqual(toolbar['width'], self.js('return document.documentElement.clientWidth'))
            self.assertGreaterEqual(menu['y'], toolbar['height'])
            self.assertTrue(self.js('return [...document.querySelectorAll("#nav-menu .tab")].every(a => a.scrollWidth <= a.clientWidth)'))
            padding = self.js('return getComputedStyle(document.body).padding' + edge.title())
            self.assertEqual(padding, str(int(menu['width'])) + 'px')
            if edge == 'right':
                self.assertEqual(menu['x'] + menu['width'], self.js('return document.documentElement.clientWidth'))
                self.assertEqual(self.js('return getComputedStyle(document.body).paddingLeft'), '0px')
            else:
                self.assertEqual(menu['x'], 0)
                self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'), '0px')
            self.assertEqual(self.node('#nav-pin-' + edge).get_attribute('aria-pressed'), 'true')
        # Pressing the selected edge returns to a closed overlay menu.
        self.node('#nav-pin-left').click()
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'overlay')
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.assertTrue(self.node('#nav-toggle').is_displayed())
        self.node('#nav-toggle').click()
        self.node('#nav-pin-right').click()
        self.assertFalse(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'right')

    def test_preferences_applied_in_head_and_migrated(self):
        for saved, expected in (('burger', 'overlay'), ('sidebar', 'left'), ('right', 'right')):
            self.js('localStorage.rbNavigation = JSON.stringify({mode:"' + saved + '",size:"icons"})')
            self.browser.get(self.url + '/head-only')
            self.assertEqual(self.js('return document.documentElement.dataset.navMode'), expected)
            self.assertEqual(self.js('return document.documentElement.dataset.navSize'), 'icons')
            self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'),
                             '64px' if expected == 'right' else '0px')
        self.js('localStorage.rbNavigation = "invalid JSON"')
        self.browser.refresh()
        self.assertEqual(self.js('return document.documentElement.dataset.navMode'), 'left')

    def test_waiting_agents_have_separate_queue(self):
        self.js("""WORK={work:[]};PENDING=[];AGENTS=[
            {id:'queued',description:'Waiting task',waiting:true,limit:4,queued:new Date().toISOString()},
            {id:'active',description:'Active task',started:new Date().toISOString()}
        ];renderWork()""")
        self.assertEqual([n.text for n in self.browser.find_elements(By.CSS_SELECTOR, '#work h1')],
                         ['Очередь заданий · 1', 'В работе · 1'])
        tables = self.browser.find_elements(By.CSS_SELECTOR, '#work table')
        self.assertIn('Active task', tables[1].text)
        self.assertNotIn('Waiting task', tables[1].text)
        self.assertIn('Waiting task', tables[0].text)
        self.assertIn('В очереди', tables[0].text)
        self.js('AGENTS=AGENTS.filter(a=>a.waiting);renderWork()')
        self.assertNotIn('В работе', self.node('#work').text)

    def test_task_queue_shows_blockers_and_empty_state_on_home(self):
        self.js("""WORK={work:[]};PENDING=[];AGENTS=[];TASK_EVENTS=[
            {line:7,kind:'rework',summary:'sample: fix',status:'blocked',
             execution:{job_id:'original',reason:'Hasher unavailable'}}
        ];renderWork()""")
        work = self.node('#work')
        self.assertTrue(work.is_displayed())
        self.assertIn('Очередь заданий · 0', work.text)
        self.assertIn('Hasher unavailable', work.text)
        self.assertIn('Требуют доработки · 1', work.text)
        self.js("TASK_EVENTS[0].execution.triage={status:'question',decision_id:'operator'};renderWork()")
        self.assertIn('Очередь заданий · 0', work.text)
        self.assertIn('sample: fix', work.text)
        self.assertIn('Ждут решения · 1', work.text)
        self.assertNotIn('Hasher unavailable', work.text)
        self.js("TASK_EVENTS[0].execution.triage={status:'internal-repair-pending'};DLIST=[{id:'operator',source_job:'original'}];renderWork()")
        self.assertIn('Очередь заданий · 0', work.text)
        self.assertIn('Ждут решения · 1', work.text)
        self.js("DLIST[0].answer='Continue';renderWork()")
        self.assertIn('Требуют доработки · 1', work.text)
        self.js('DLIST=[]')
        self.assertFalse(work.find_elements(By.TAG_NAME, 'details'))
        self.assertFalse(self.node('#queue').is_displayed())
        self.js('TASK_EVENTS=[];renderWork()')
        self.assertIn('Очередь заданий · 0', work.text)
        self.assertIn('Нет ожидающих заданий', work.text)

    def test_internal_repair_owner_is_visible_without_inventing_assignment(self):
        self.js("""WORK={work:[]};PENDING=[];AGENTS=[];DLIST=[];TASK_EVENTS=[
          {line:1,status:'blocked',summary:'Coordinator',execution:{job_id:'a',triage:{repair:{owner:'coordinator',status:'awaiting-coordinator'}}}},
          {line:2,status:'failed',summary:'Internal',execution:{job_id:'b',triage:{repair:{owner:'gpt-6-astra',status:'scheduled'}}}},
          {line:3,status:'blocked',summary:'Unassigned',execution:{job_id:'c'}},
          {line:4,status:'blocked',summary:'Queued check',execution:{job_id:'d',pending_work:{status:'queued',job_id:'check'}}}
        ];renderWork()""")
        work = self.node('#work')
        self.assertIn('Ждут разбора основной сессией · 1', work.text)
        self.assertIn('Ждёт разбора основной сессией', work.text)
        self.assertIn('Ждут внутреннего агента · 1', work.text)
        self.assertIn('Требуют доработки · 1', work.text)
        self.assertIn('Внутренняя проверка в очереди', work.text)
        self.js("TASK_EVENTS[3].execution.pending_work.status='running';renderWork()")
        self.assertIn('Внутренняя проверка выполняется', work.text)

    def test_dependency_wait_is_visible_separately_from_ready_queue(self):
        self.js("""WORK={work:[]};PENDING=[];DLIST=[];TASK_EVENTS=[];
          AGENTS=[{id:'backport',waiting:true,packages:['node'],prerequisite_task:438178}];renderWork()""")
        work = self.node('#work')
        self.assertIn('Очередь заданий · 0', work.text)
        self.assertIn('Ждут другую задачу · 1', work.text)
        self.assertIn('Ждёт задачу #438178', work.text)
        self.assertIn('node', work.text)
        self.assertTrue(work.find_elements(By.CSS_SELECTOR, 'a[href="/review#card-438178"]'))

    def test_task_questions_appear_on_home_and_task_card(self):
        self.js("""DF='';LASTS={review:[{task:437742},{task:42,live:{state:'EPERM'},summary_only:'Sent'}],decisions:[
          {id:'sent',task:42,title:'Sent question',card:{packages:['sample']}},
          {id:'task-question',task:437742,title:'Choose source package',text:'Task question',options:['First','Second'],card:{task:437742}},
          {id:'standalone',title:'Separate question',text:'No task yet',options:['Proceed'],packages:[]}
        ]};renderDecisions(LASTS.decisions,true)""")
        self.assertIn('Sent question', self.node('#dq-sent').text)
        self.assertEqual(self.node('#dq-sent .task').get_attribute('href'), self.url + '/review#card-42')
        self.assertIn('Separate question', self.node('#decisions').text)
        self.assertIn('Choose source package', self.node('#decisions').text)
        self.assertIn('Choose source package', self.js('return cardQuestions({task:437742})'))
        self.js('LASTS.decisions=LASTS.decisions.slice(1,2);renderDecisions(LASTS.decisions,true)')
        self.assertTrue(self.node('#decsec').is_displayed())
        self.assertEqual(self.js('return DLIST.length'), 1)
        self.assertIn('Choose source package', self.js('return cardQuestions({task:437742})'))

    def test_state_filter_and_sent_question(self):
        FixtureHandler.review_fixture = [
            dict(task=42, packages=['sample'], live=dict(state='EPERM', subtasks='sample=1'),
                 summary_only='Sent', commit_blockers=['Sent']),
            dict(task=43, packages=['other'], live=dict(state='TESTED'))]
        self.addCleanup(setattr, FixtureHandler, 'review_fixture', [])
        self.browser.get(self.url + '/review')
        self.wait.until(lambda b: b.find_element(By.ID, 'card-42'))
        self.js("""LASTS.decisions=[{id:'sent',task:42,title:'Sent question',card:{packages:['sample']}}];
                   renderReview(true)""")
        self.assertIn('Sent question', self.node('#card-42').text)
        self.assertFalse(self.node('#card-42').find_elements(By.CSS_SELECTOR, '.sel'))
        self.node('#slegend [data-state="EPERM"]').click()
        self.assertEqual(self.js("return [...document.querySelectorAll('#review .card')].map(c=>c.id)"), ['card-42'])
        self.assertIn('1 из 2', self.node('#nreview').text)
        self.node('#slegend [data-state=""]').click()
        self.assertEqual(self.js("return document.querySelectorAll('#review .card').length"), 2)

    def test_each_patch_has_a_separate_pr_action(self):
        self.js("""document.querySelector('#work').innerHTML=upstreamHtml({task:438432,upstream:[
          {title:'fix-one.patch',patch:'fix-one.patch',project:'example/repo',status:'proposed'},
          {title:'fix-two.patch',patch:'fix-two.patch',project:'example/repo',status:'proposed'}
        ]})""")
        work = self.node('#work')
        self.assertIn('fix-one.patch', work.text)
        self.assertIn('fix-two.patch', work.text)
        buttons = work.find_elements(By.CSS_SELECTOR, 'button[onclick^="upstreamAct"]')
        self.assertEqual(len(buttons), 2)
        self.assertIn('438432,0', buttons[0].get_attribute('onclick'))
        self.assertIn('438432,1', buttons[1].get_attribute('onclick'))

    def test_burger_keyboard_and_saved_mode(self):
        self.configure('overlay')
        self.browser.refresh()
        self.assertTrue(self.node('#nav-toggle').is_displayed())
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.assertEqual(self.js('return getComputedStyle(document.body).paddingLeft'), '0px')
        self.node('#nav-toggle').click()
        self.assertTrue(self.js('return document.querySelector("#nav-menu").matches(":modal")'))
        self.assertTrue(self.js('const m=document.querySelector("#nav-menu").getBoundingClientRect(),t=document.querySelector(".topbar").getBoundingClientRect();return Math.abs(m.top-t.bottom)<1 && Math.abs(m.bottom-innerHeight)<1'))
        self.assertEqual(self.node('#nav-toggle').get_attribute('aria-expanded'), 'true')
        # At the boundary Chromium may give one Tab to browser chrome, then wrap.
        self.node('#nav-pin-right').send_keys(Keys.TAB, Keys.TAB)
        self.assertTrue(self.js('return document.querySelector("#nav-menu").contains(document.activeElement)'))
        self.browser.switch_to.active_element.send_keys(Keys.ESCAPE)
        self.wait.until(lambda b: not self.node('#nav-menu').is_displayed()
                        and self.node('#nav-toggle').get_attribute('aria-expanded') == 'false')
        self.assertEqual(self.js('return document.activeElement.id'), 'nav-toggle')
        self.assertEqual(self.node('#nav-toggle').get_attribute('aria-expanded'), 'false')
        self.configure('left', 'icons')
        self.assertFalse(self.node('.tab .nav-label').is_displayed())

    def test_mobile_preserves_desktop_preference(self):
        self.configure('right', 'icons')
        self.browser.execute_cdp_cmd('Emulation.setDeviceMetricsOverride',
                                     dict(width=768, height=844, deviceScaleFactor=1, mobile=True))
        self.wait.until(lambda b: self.node('#nav-toggle').is_displayed())
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.node('#nav-toggle').click()
        self.assertTrue(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(self.node('#nav-collapse').text, '')
        self.assertEqual(self.node('#nav-collapse').accessible_name, 'Закрыть меню')
        self.assertEqual(self.node('#nav-collapse').get_attribute('title'), 'Закрыть меню')
        self.assertFalse(self.node('#nav-pin-left').is_enabled())
        self.assertFalse(self.node('#nav-pin-right').is_enabled())
        self.assertEqual(self.js('return getComputedStyle(document.body).paddingRight'), '0px')
        self.assertTrue(self.js('return document.documentElement.scrollWidth <= innerWidth'))
        self.node('.tab[href="/bugs"]').click()
        self.wait.until(lambda b: 'sample-package' in self.node('#blist').text)
        self.assertFalse(self.node('#nav-menu').is_displayed())
        self.browser.execute_cdp_cmd('Emulation.clearDeviceMetricsOverride', {})
        self.wait.until(lambda b: self.node('#nav-menu').is_displayed())
        self.assertFalse(self.node('.tab .nav-label').is_displayed())
        self.assertEqual(json.loads(self.js('return localStorage.rbNavigation')),
                         {'mode': 'right', 'size': 'icons'})

    def test_build_reload_only_blocked_by_modal(self):
        self.wait.until(lambda b: b.execute_script('return BUILD0 === "fixture"'))
        before = FixtureHandler.visits['/']
        self.node('#nav-preferences').click()
        self.js('staleBuild("new-build")')
        self.assertIn('Packboat обновлён', self.node('#upd').text)
        self.assertEqual(FixtureHandler.visits['/'], before)
        self.node('#nav-settings button').click()
        self.js('staleBuild("new-build")')
        self.wait.until(lambda b: FixtureHandler.visits['/'] > before)


if __name__ == '__main__':
    unittest.main()
