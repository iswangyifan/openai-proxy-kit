"""实际 GTK 窗口与截图验证；固定离线状态，不触发代理或服务操作。"""
import ctypes
import ctypes.util
import os
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock, patch

APP_ROOT = Path(os.environ.get('OPK_TEST_APP_ROOT', Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(APP_ROOT / 'scripts'))
fixture_home = tempfile.TemporaryDirectory(prefix='opk-desktop-')
os.environ['HOME'] = fixture_home.name
os.environ['KIT_ENV'] = str(Path(fixture_home.name) / '.local/share/openai-proxy-kit/kit.env')
import gui
from gi.repository import Adw, Gio, GLib

gui.query_status = lambda: {
    'phase': 'off', 'running': False, 'installed': False, 'sys_proxy': 'none',
    'proxy_owned': False, 'services': {}, 'nodes': [], 'group_now': None,
    'disk_mode': None, 'api_mode': None, 'api_available': False, 'node_check_generation': None,
    'injected': 0, 'checked_at': '离线测试',
}
app = gui.KitApp()
app.set_application_id('io.github.opk.DesktopTest')
app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
app.tray.start = lambda: None
app.follower.start = lambda: None
errors = []
out = Path(__file__).resolve().parents[1] / '.artifacts'
out.mkdir(exist_ok=True)


def capture(name):
    # PyGObject 不能转换所有 GskRenderNode 子类，直接调用 GTK 渲染 API。
    paintable = app.paintable
    snapshot = gui.Gtk.Snapshot.new()
    paintable.snapshot(snapshot, app.window.get_width(), app.window.get_height())
    gtk = ctypes.CDLL(ctypes.util.find_library('gtk-4'))
    capsule_pointer = ctypes.pythonapi.PyCapsule_GetPointer
    capsule_pointer.argtypes = [ctypes.py_object, ctypes.c_char_p]
    capsule_pointer.restype = ctypes.c_void_p
    gtk.gtk_snapshot_to_node.argtypes = [ctypes.c_void_p]
    gtk.gtk_snapshot_to_node.restype = ctypes.c_void_p
    gtk.gsk_renderer_render_texture.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    gtk.gsk_renderer_render_texture.restype = ctypes.c_void_p
    gtk.gdk_texture_save_to_png.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
    gtk.gdk_texture_save_to_png.restype = ctypes.c_int
    gtk.gsk_render_node_unref.argtypes = [ctypes.c_void_p]
    gtk.g_object_unref.argtypes = [ctypes.c_void_p]
    node = gtk.gtk_snapshot_to_node(capsule_pointer(snapshot.__gpointer__, None))
    assert node, '窗口必须已经渲染'
    texture = gtk.gsk_renderer_render_texture(
        capsule_pointer(app.window.get_renderer().__gpointer__, None), node, None)
    try:
        assert gtk.gdk_texture_save_to_png(texture, str(out / name).encode()), '截图写入失败'
    finally:
        gtk.g_object_unref(texture)
        gtk.gsk_render_node_unref(node)


def check():
    try:
        app.activate()
        if not hasattr(app, 'paintable'):
            app.paintable = gui.Gtk.WidgetPaintable.new(app.window)
            GLib.timeout_add(500, check)
            return False
        app.window.apply_status(gui.query_status())
        assert app.window.state_title.get_text() == '代理已关闭'
        assert app.window.openai_value.get_text() == '未检测'
        assert not app.window.power_btn.get_sensitive()
        assert app.window.stack.get_child_by_name('logs') is not None
        direct = dict(gui.query_status(), installed=True, disk_mode='direct', api_mode='direct',
                      services={'mihomo': True, 'controller': False, 'guard': False})
        app.window.apply_status(direct)
        assert app.window.state_pill.get_text() == '直连模式'
        assert app.window.proxy_value.get_text() == '直连'
        assert app.window.service_value.get_text() == '核心运行中'
        assert not app.window.openai_btn.get_sensitive()
        assert app.window.state_pill.get_text() != '已连接'
        app.window.apply_status(dict(gui.query_status(), phase='partial', installed=True,
            services={'mihomo': True}, api_available=False, issues=['节点读取失败：测试错误说明']))
        assert app.window.current_node.get_text() == '节点读取失败'
        assert '测试错误说明' in app.window.state_detail.get_text()
        assert app.window.repair_btn.get_visible(), '异常状态必须显示一键修复按钮'
        app.window.apply_status(gui.query_status())
        assert not app.window.repair_btn.get_visible()
        capture('dashboard.png')
        app.logs.add('操作', '离线桌面测试：启动失败反馈', 'ERROR')
        app.logs.add('mihomo', '离线桌面测试：日志内容示例')
        app.window.show_page('logs')
        app.window.follow_switch.set_active(False)
        GLib.timeout_add(700, log_check)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def log_check():
    try:
        app.window._render_logs()
        assert '启动失败反馈' in app.window.filtered_log_text()
        capture('logs.png')
        app.window.show_page('nodes')
        status = dict(gui.query_status(), nodes=['离线测试节点 A', '很长的离线测试节点名称 / 中文与 English'],
                      group_now='离线测试节点 A', node_check_generation='fixture')
        app.status = status
        app.window.apply_status(status)
        assert not app.window.node_rows, '未检测节点不能默认显示为可达'
        assert app.window.node_empty.get_visible()
        app.window.show_all_nodes.set_active(True)
        assert '未检测' in app.window.node_rows['离线测试节点 A'][1].get_text()
        app.window.delay_cache = {'generation': 'fixture', 'results': {
            '离线测试节点 A': {'ok': True, 'milliseconds': 244, 'checked_at': time.time()},
            '很长的离线测试节点名称 / 中文与 English': {'ok': False, 'milliseconds': 0, 'checked_at': time.time()}}}
        app.window.show_all_nodes.set_active(False)
        assert list(app.window.node_rows) == ['离线测试节点 A']
        assert '公开端点可达' in app.window.node_rows['离线测试节点 A'][1].get_text()
        app.window.show_all_nodes.set_active(True)
        assert '检测失败' in app.window.node_rows['很长的离线测试节点名称 / 中文与 English'][1].get_text()
        app.window.apply_status(dict(status, node_check_generation='changed'))
        assert '已过期' in app.window.node_rows['离线测试节点 A'][1].get_text()
        app.window.apply_status(status)
        first = app.window.node_rows['离线测试节点 A'][0]
        app.window.apply_status(status)
        assert app.window.node_rows['离线测试节点 A'][0] is first, '状态刷新不应重建节点'
        gui.query_status = lambda: status
        fixture_batch = app.window.delay_cache
        gui.check_nodes = lambda: fixture_batch
        app.window.delay_btn.emit('clicked')
        assert app.busy and not app.window.delay_btn.get_sensitive()
        GLib.timeout_add(100, node_detection_ready)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def node_detection_ready():
    if app.busy:
        return True
    try:
        assert '公开端点可达' in app.window.node_rows['离线测试节点 A'][1].get_text()
        assert '检测于' in app.window.node_rows['离线测试节点 A'][2].get_text()
        GLib.timeout_add(700, light_nodes)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def light_nodes():
    try:
        capture('nodes-light.png')
        app.style = Adw.StyleManager.get_default()
        app.style.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        GLib.timeout_add(700, dark_check)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def dark_check():
    try:
        capture('nodes-dark.png')
        app.window.set_default_size(820, 740)
        GLib.timeout_add(500, narrow_nodes)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def narrow_nodes():
    try:
        assert app.window.get_width() <= 820, '节点页不应撑破窄窗口'
        capture('nodes-narrow.png')
        app.window.set_default_size(1080, 740)
        app.window.show_page('tools')
        assert app.window.subscription.get_text() == ''
        gui.ENV['INSTALL_HOME'] = 'offline-fixture'
        app.window.apply_status(gui.query_status())
        assert not app.window.subscription.get_sensitive()
        assert app.window.configure_btn.get_child().get_last_child().get_text() == '升级内置控制器'
        gui.ENV.clear()
        gui.runtime.refresh_config()
        app.style.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        app.window.show_page('websites')
        app.window.website_switches['antigravity'].set_active(True)
        app.window.website_switches['github'].set_active(True)
        app.window.website_domains.get_buffer().set_text(' EXTRA.example. ')
        app.window.website_direct_domains.get_buffer().set_text('https://work.example/runtime/packages\nwork.lan')
        assert app.window.site_dirty
        app.window.website_save.emit('clicked')
        GLib.timeout_add(200, website_saved)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def website_saved():
    if app.busy:
        return True
    try:
        profile = Path(fixture_home.name) / '.local/share/openai-proxy-kit/website-routing.json'
        assert profile.exists(), '保存按钮必须写入真实的私有设置文件'
        assert profile.stat().st_mode & 0o777 == 0o600
        value = json.loads(profile.read_text())
        assert value['enabled'] == ['antigravity', 'github'] and value['domains'] == ['extra.example']
        assert value['direct_domains'] == ['work.example', 'work.lan']
        assert not app.window.site_dirty
        assert not app.window.website_check.get_sensitive(), '配置订阅前不可检测'
        assert app.window.stack.get_visible_child_name() == 'websites', (
            app.window.stack.get_visible_child_name(), app.window.nav.get_selected_row().get_index(),
            [(entry.source, entry.message) for entry in app.logs.snapshot()])
        app.paintable = gui.Gtk.WidgetPaintable.new(app.window)
        app.window.set_default_size(1080, 740)
        app.window.present()
        app.window.queue_draw()
        GLib.timeout_add(400, website_capture)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def website_capture():
    try:
        assert app.window.stack.get_visible_child_name() == 'websites'
        capture('websites.png')
        profile = Path(fixture_home.name) / '.local/share/openai-proxy-kit/website-routing.json'
        before = profile.read_bytes()
        app.window.website_domains.get_buffer().set_text('https://user:pass@example.com/path')
        app.window.website_save.emit('clicked')
        assert '第 1 行' in app.window.sites_message.get_text()
        assert profile.read_bytes() == before, '无效输入不得覆盖已保存设置'
        app.window.reload_site_profile()
        active = dict(gui.query_status(), running=True, phase='on', installed=True, group_now='示例节点 A',
                      disk_mode='rule', api_mode='rule', sys_proxy='manual', proxy_owned=True,
                      services={'mihomo': True, 'controller': True, 'guard': True},
                      node_check_generation='site-generation')
        gui.query_status = lambda: active
        app.status = active
        app._publish()
        gui.runtime.check_websites = Mock(return_value={
            'openai': {'ok': True, 'detail': '公开端点可达'},
            'antigravity': {'ok': True, 'detail': 'Google 登录端点可达'},
            'github': {'ok': False, 'detail': 'HTTP 403 或响应不符合预期'},
            'youtube': {'ok': None, 'detail': '预设未启用'}})
        app.window.website_check.emit('clicked')
        assert app.busy and not app.window.website_save.get_sensitive()
        GLib.timeout_add(100, website_detected)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def website_detected():
    if app.busy:
        return True
    try:
        active = app.status
        assert app.window.website_results['openai'].get_text() == '公开端点可达'
        assert 'Google 登录端点可达' in app.window.website_results['antigravity'].get_text()
        assert '403' in app.window.website_results['github'].get_text()
        assert app.window.website_results['youtube'].get_text() == '预设未启用'
        assert app.window.website_save.get_sensitive()
        assert app.window.openai_value.get_text() == '成功', '网站检测应同步 OpenAI 缓存'
        gui.runtime.check_websites.assert_called_once_with()
        for _ in range(3):
            app.window.apply_status(active)
        assert gui.runtime.check_websites.call_count == 1, '刷新不得重复探测公开端点'
        app.window._store_openai_result({'ok': False, 'detail': '公开端点检测失败'},
                                       app.window._openai_context(active))
        assert app.window.openai_value.get_text() == '失败'
        direct = dict(active, running=False, phase='off', disk_mode='direct', api_mode='direct',
                      sys_proxy='none', proxy_owned=False,
                      services={'mihomo': True, 'controller': False, 'guard': False})
        for changed in (dict(active, group_now='示例节点 B'),
                        dict(active, node_check_generation='changed'), direct):
            app.window._store_openai_result({'ok': True, 'detail': '公开端点可达'},
                                           app.window._openai_context(active))
            app.window.apply_status(changed)
            assert app.window.openai_value.get_text() == '未检测'
            assert app.window.website_results['openai'].get_text() == '未检测'
            gui.runtime.check_websites.assert_called_once_with()
        assert not app.window.openai_btn.get_sensitive()
        assert not app.window.website_check.get_sensitive()
        app.status = active
        app.window.apply_status(active)
        with patch.object(app, 'task', side_effect=lambda work, completed, title: completed(work())):
            app.window.check_openai()
        assert gui.runtime.check_websites.call_count == 2, '只有手动检测才增加公开端点请求'
        assert app.window.openai_value.get_text() == '成功'
        with patch.object(app, 'quit') as quit_app:
            app._verify_stopped(direct)
            quit_app.assert_called_once_with()
        full_stop = dict(direct, disk_mode='rule', api_mode=None,
                         services={'mihomo': False, 'controller': False, 'guard': False})
        with patch.object(app, 'quit') as quit_app:
            app._verify_stopped(full_stop)
            quit_app.assert_called_once_with()
        rejected = (
            dict(direct, services={'mihomo': True, 'controller': True, 'guard': False}),
            dict(direct, services={'mihomo': True, 'controller': False, 'guard': True}),
            dict(direct, proxy_owned=True), dict(direct, injected=1), dict(direct, api_mode='rule'),
        )
        for status in rejected:
            with patch.object(app, 'quit') as quit_app:
                app._verify_stopped(status)
                quit_app.assert_not_called()
        app.status = active
        app.window.apply_status(active)
        app.window.show_page('websites')
        scroll = app.window.stack.get_child_by_name('websites').get_content()
        adjustment = scroll.get_vadjustment()
        adjustment.set_value(adjustment.get_upper() - adjustment.get_page_size())
        app.window.set_default_size(820, 740)
        GLib.timeout_add(400, direct_website_capture)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def direct_website_capture():
    try:
        assert app.window.get_width() <= 820, '直连名单不应撑破窄窗口'
        capture('websites-direct-narrow.png')
        app.window.show_page('overview')
        GLib.timeout_add(400, compact_overview)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def compact_overview():
    try:
        assert app.window.get_width() <= 820, '仪表盘不应撑破窄窗口'
        assert app.window.overview_hero.get_height() < 210, '主控区域不能被状态卡撑高'
        capture('dashboard-compact-narrow.png')
        app.window.set_default_size(1080, 740)
        GLib.timeout_add(400, overview_wide)
    except Exception as exc:
        errors.append(exc)
        app.quit()
    return False


def overview_wide():
    try:
        assert app.window.overview_hero.get_height() < 170
        capture('dashboard-compact.png')
        # 不启动真实浏览器，验证自动认证 URI 和启动失败反馈均不泄露密钥。
        url = 'http://127.0.0.1:19097/ui/#/setup?secret=SYNTHETIC_PANEL_SECRET'
        launcher = Mock()
        launcher.launch.side_effect = lambda parent, cancel, callback: callback(launcher, object())
        def immediate(work, completed, title):
            completed(work())
        with patch.object(app, 'task', side_effect=immediate), \
             patch.object(gui.runtime, 'panel_connection_url', return_value=url), \
             patch.object(gui.Gtk.UriLauncher, 'new', return_value=launcher) as create:
            app.window.open_panel()
            create.assert_called_once_with(url)
            launcher.launch_finish.assert_called_once()
            launcher.launch_finish.side_effect = GLib.Error('private URI: ' + url)
            app.window.open_panel()
        logs = '\n'.join(entry.message for entry in app.logs.snapshot())
        assert 'SYNTHETIC_PANEL_SECRET' not in logs
        assert '浏览器未能打开高级管理' in logs
    except Exception as exc:
        errors.append(exc)
    finally:
        app.quit()
    return False


GLib.timeout_add(1000, check)
GLib.timeout_add_seconds(25, lambda: (errors.append(RuntimeError('desktop timeout')), app.quit(), False)[-1])
app.run([sys.argv[0]])
if errors:
    raise errors[0]
assert app.follower.process is None
fixture_home.cleanup()
print('PASS: GTK 页面、日志、节点、网站真实保存及校验、深色模式和资源回收')
