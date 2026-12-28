#!/usr/bin/env python3
"""GTK4 控制台：仪表盘、节点、实时日志、托盘及首次配置。"""
import os
import json
import sys
import threading
import time
import runtime
from node_checks import node_rows
from pathlib import Path

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
from gi.repository import Adw, Gio, GLib, Gtk, Pango

from runtime import (ASSETS, ENV, ROOT, SWITCH_BIN,
                     UNITS, LogFollower, LogStore, command, check_nodes, load_env,
                     mihomo_get, put_node, query_status, run_switch)
from tray import Tray

APP_ID = 'io.github.opk.Console'
STATE_LABELS = {'on': '代理已开启', 'off': '代理已关闭', 'partial': '代理需要检查', 'busy': '正在处理…'}


def label(text='', css=None, wrap=False):
    widget = Gtk.Label(label=text, xalign=0, wrap=wrap)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    if css:
        widget.add_css_class(css)
    return widget


def box(*children, vertical=True, spacing=12, **kwargs):
    widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL if vertical else Gtk.Orientation.HORIZONTAL,
                     spacing=spacing, **kwargs)
    for child in children:
        widget.append(child)
    return widget


def button(text, callback, icon=None, css='secondary'):
    widget = Gtk.Button(css_classes=[css])
    children = ([Gtk.Image(icon_name=icon)] if icon else []) + [Gtk.Label(label=text)]
    widget.set_child(box(*children, vertical=False, spacing=8, halign=Gtk.Align.CENTER))
    widget.connect('clicked', callback)
    return widget


def card(title, icon, *children, hero=False):
    heading = box(Gtk.Image(icon_name=icon), label(title, 'section-title', True), vertical=False, spacing=9)
    return box(heading, *children, spacing=16, css_classes=['surface'] + (['hero'] if hero else []))


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='openai-proxy-kit · 代理控制台')
        self.app = app
        self.set_default_size(1080, 740)
        self.add_css_class('opk')
        self.delay_cache, self.node_rows = {}, {}
        self.node_names = ()
        self.openai_cache = None
        self.subscription_preview = None
        self.log_revision, self.log_filters = -1, None
        self.connect('close-request', self._close_requested)
        self.connect('notify::visible', self._visibility_changed)
        provider = Gtk.CssProvider()
        provider.load_from_path(str(ASSETS / 'style.css'))
        Gtk.StyleContext.add_provider_for_display(self.get_display(), provider,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        Gtk.IconTheme.get_for_display(self.get_display()).add_search_path(str(ASSETS / 'icons'))
        Gtk.Window.set_default_icon_name('openai-proxy-kit')
        self.style_manager = Adw.StyleManager.get_default()
        self.style_manager.connect('notify::dark', self._theme_changed)
        self._theme_changed()
        self.overlay = Adw.ToastOverlay()
        self.set_content(self.overlay)
        self.stack = Gtk.Stack(hexpand=True, vexpand=True,
                               transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.stack.set_hhomogeneous(False)
        self.stack.connect('notify::visible-child-name', self._page_changed)
        self.sidebar = self._sidebar()
        header = Adw.HeaderBar()
        header.set_title_widget(Gtk.Label(label='代理控制台'))
        toggle = Gtk.ToggleButton(icon_name='sidebar-show-symbolic', active=True, tooltip_text='显示或隐藏导航')
        toggle.connect('toggled', lambda b: self.sidebar.set_visible(b.get_active()))
        header.pack_start(toggle)
        header.pack_end(button('查看日志', lambda *_: self.show_page('logs'), 'utilities-terminal-symbolic'))
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(header)
        toolbar.set_content(self.stack)
        self.overlay.set_child(box(self.sidebar, toolbar, vertical=False, spacing=0))
        self._overview_page()
        self._nodes_page()
        self._websites_page()
        self._logs_page()
        self._tools_page()
        self.show_page('overview')
        self.log_timer = GLib.timeout_add(400, self._render_logs)

    def _theme_changed(self, *_):
        if self.style_manager.get_dark():
            self.add_css_class('dark')
        else:
            self.remove_css_class('dark')

    def _sidebar(self):
        logo = Gtk.Image.new_from_file(str(ASSETS / 'icons/openai-proxy-kit.svg'))
        logo.set_pixel_size(38)
        brand = box(logo, box(label('Proxy Kit', 'brand'), label('应用与网络分流', 'brand-note'), spacing=3),
                    vertical=False, spacing=10)
        self.nav = Gtk.ListBox(selection_mode=Gtk.SelectionMode.SINGLE, vexpand=True)
        self.pages = ['overview', 'nodes', 'websites', 'logs', 'tools']
        for name, icon in [('仪表盘', 'view-grid-symbolic'), ('代理节点', 'network-server-symbolic'),
                           ('代理网站', 'web-browser-symbolic'),
                           ('实时日志', 'utilities-terminal-symbolic'), ('工具与设置', 'preferences-system-symbolic')]:
            row = Gtk.ListBoxRow()
            row.set_child(box(Gtk.Image(icon_name=icon), label(name), vertical=False, spacing=12))
            self.nav.append(row)
        self.nav.connect('row-selected', lambda _n, row: self.stack.set_visible_child_name(
            self.pages[row.get_index()]) if row else None)
        self.tray_label = label('正在检测托盘支持', 'footer', True)
        sidebar = box(brand, self.nav, box(self.tray_label, label('AI 访问 · 内网直连切换', 'footer', True), spacing=8),
                      spacing=28, css_classes=['sidebar'])
        sidebar.set_size_request(194, -1)
        return sidebar

    def _page(self, key, title, subtitle):
        content = box(box(label(title, 'page-title'), label(subtitle, 'page-subtitle', True), spacing=3), spacing=12,
                      css_classes=['content'])
        self.stack.add_named(Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=content), key)
        return content

    def _overview_page(self):
        page = self._page('overview', '仪表盘', '查看本机连接，管理代理节点和应用分流。')
        self.state_pill = label('正在读取', 'pill')
        self.state_pill.set_halign(Gtk.Align.START)
        self.state_title = label('正在读取状态', 'state-title')
        self.state_detail = label('正在核对服务与系统代理配置。', 'detail', True)
        self.power_btn = button('开启代理', self.on_power_clicked, 'system-shutdown-symbolic', 'power')
        self.power_btn.set_halign(Gtk.Align.START)
        self.repair_btn = button('一键修复', self.on_repair_clicked, 'emblem-ok-symbolic', 'repair')
        self.repair_btn.set_tooltip_text('自动备份并清理残留启动器，将核心与系统代理恢复到干净状态')
        self.repair_btn.set_visible(False)
        self.spinner = Gtk.Spinner()
        status_heading = box(self.state_title, self.state_pill, vertical=False, spacing=12)
        status_heading.set_valign(Gtk.Align.CENTER)
        status_copy = box(status_heading, self.state_detail, spacing=6)
        status_copy.set_hexpand(True)
        controls = box(self.repair_btn, self.power_btn, self.spinner, vertical=False, spacing=8)
        controls.set_valign(Gtk.Align.CENTER)
        hero = box(status_copy, controls, vertical=False, spacing=20,
                   css_classes=['surface', 'hero'])
        self.overview_hero = hero
        hero.set_hexpand(True)
        hero.set_valign(Gtk.Align.START)
        page.append(hero)
        self.sub_alert_title = label('订阅状态需要注意', 'section-title', True)
        self.sub_alert_detail = label('', 'detail', True)
        sub_alert_copy = box(self.sub_alert_title, self.sub_alert_detail, spacing=3, hexpand=True)
        self.sub_alert_check_btn = button('校验订阅', self.check_current_subscription, 'view-refresh-symbolic')
        self.sub_alert_replace_btn = button('更换订阅', self.open_subscription_settings, 'document-edit-symbolic', 'repair')
        self.sub_alert_box = box(
            Gtk.Image(icon_name='dialog-warning-symbolic'),
            sub_alert_copy,
            box(self.sub_alert_check_btn, self.sub_alert_replace_btn, vertical=False, spacing=8, valign=Gtk.Align.CENTER),
            vertical=False, spacing=12, css_classes=['alert-banner', 'alert-error'],
        )
        self.sub_alert_box.set_visible(False)
        page.append(self.sub_alert_box)
        self.proxy_value, self.proxy_detail = label('—', 'value', True), label('读取代理模式', 'detail', True)
        self.service_value, self.service_detail = label('—', 'value'), label('读取本地核心状态', 'detail', True)
        self.openai_value = label('未检测', 'value')
        self.openai_detail = label('公开端点仅在手动检测时访问', 'detail', True)
        self.openai_btn = button('检测公开端点', self.check_openai, 'network-transmit-symbolic')
        self.openai_btn.set_halign(Gtk.Align.START)
        for detail in (self.service_detail, self.proxy_detail, self.openai_detail):
            detail.set_max_width_chars(22)
        status_grid = Gtk.FlowBox(column_spacing=12, row_spacing=12, homogeneous=True,
                                  min_children_per_line=1, max_children_per_line=3,
                                  selection_mode=Gtk.SelectionMode.NONE)
        for item in (
                card('本地核心状态', 'system-run-symbolic', self.service_value, self.service_detail),
                card('规则代理/直连', 'network-transmit-receive-symbolic', self.proxy_value, self.proxy_detail),
                card('ChatGPT 公开端点检测', 'web-browser-symbolic', self.openai_value, self.openai_detail,
                     self.openai_btn)):
            item.add_css_class('status-card')
            item.set_spacing(8)
            item.set_size_request(140, -1)
            status_grid.append(item)
        page.append(status_grid)
        self.current_node, self.node_detail = label('尚未选择', 'value', True), label('启动代理后可查看候选节点', 'detail', True)
        self.overview_sub_detail = label('', 'detail', True)
        self.overview_sub_detail.set_visible(False)
        node_btn = button('管理节点', lambda *_: self.show_page('nodes'), 'go-next-symbolic')
        node_btn.set_halign(Gtk.Align.START)
        self.overview_sub_btn = button('校验/更换订阅', self.open_subscription_settings, 'document-properties-symbolic')
        self.overview_sub_btn.set_halign(Gtk.Align.START)
        node_actions = Gtk.FlowBox(column_spacing=8, row_spacing=8, homogeneous=False,
                                   min_children_per_line=1, max_children_per_line=2,
                                   selection_mode=Gtk.SelectionMode.NONE)
        node_actions.append(node_btn)
        node_actions.append(self.overview_sub_btn)
        node_card = card('当前节点', 'network-server-symbolic', self.current_node, self.node_detail,
                         self.overview_sub_detail, node_actions)
        node_card.set_spacing(10)
        self.apps_value = label('—', 'value')
        sites_btn = button('管理代理网站', lambda *_: self.show_page('websites'), 'go-next-symbolic')
        sites_btn.set_halign(Gtk.Align.START)
        apps = card('应用代理配置', 'application-x-executable-symbolic', self.apps_value,
                    label('启动器变更后，请完全退出应用并从菜单重新打开。', 'detail', True), sites_btn)
        apps.set_spacing(10)
        grid = Gtk.Grid(column_spacing=14, row_spacing=14, column_homogeneous=True)
        grid.attach(node_card, 0, 0, 1, 1)
        grid.attach(apps, 1, 0, 1, 1)
        page.append(grid)
        quick_copy = box(label('快捷操作与设置', 'section-title', True),
                         label('随时调整订阅、启动器适配、运行链路诊断或查看实时日志。', 'detail', True), spacing=4)
        quick_copy.set_hexpand(True)
        quick_actions = box(
            button('工具与设置', lambda *_: self.show_page('tools'), 'preferences-system-symbolic'),
            button('链路诊断', self.diagnose, 'system-search-symbolic'),
            button('实时日志', lambda *_: self.show_page('logs'), 'utilities-terminal-symbolic'),
            vertical=False, spacing=8, valign=Gtk.Align.CENTER)
        page.append(box(quick_copy, quick_actions, vertical=False, spacing=14, css_classes=['surface', 'quick-bar']))
        page.append(box(Gtk.Image(icon_name='dialog-information-symbolic'),
            label('需要访问公司内网时，可关闭代理恢复直连。节点延迟不代表账号或业务请求一定可用。', wrap=True),
            vertical=False, spacing=10, css_classes=['notice']))
        self.checked = label('尚未刷新', 'detail')
        self.checked.set_hexpand(True)
        page.append(box(self.checked, button('刷新状态', lambda *_: self.app.refresh(), 'view-refresh-symbolic'),
                        vertical=False, valign=Gtk.Align.CENTER))

    def _nodes_page(self):
        page = self._page('nodes', '代理节点', '查看当前选择；切换失败时可在实时日志中查看原因。')
        self.nodes_summary = label('启动代理后显示候选节点', 'detail', True)
        self.nodes_summary.set_hexpand(True)
        self.delay_btn = button('检测 ChatGPT', self.on_delay_clicked, 'network-transmit-symbolic')
        self.panel_btn = button('高级管理', self.open_panel, 'external-link-symbolic')
        self.panel_btn.set_tooltip_text('在浏览器查看详细连接与规则，自动连接本机，无需手填地址或密钥')
        page.append(box(self.nodes_summary, self.delay_btn, self.panel_btn, vertical=False))
        self.show_all_nodes = Gtk.CheckButton(label='查看全部节点（含未检测和失败）')
        self.show_all_nodes.connect('toggled', lambda *_: self._update_nodes(self.app.status))
        page.append(self.show_all_nodes)
        page.append(label('默认仅显示 5 分钟内公开端点可达的节点，按检测耗时排序。检测不切换当前节点；'
                          '通过不保证账号登录、对话或 API 请求成功。', 'detail', True))
        page.append(label('“高级管理”用于查看详细连接和规则；日常切换节点可直接在下方操作。', 'detail', True))
        self.nodes_alert_title = label('候选节点均不可达', 'section-title', True)
        self.nodes_alert_detail = label('', 'detail', True)
        self.nodes_alert_check_btn = button('校验当前订阅', self.check_current_subscription, 'view-refresh-symbolic')
        self.nodes_alert_replace_btn = button('更换订阅', self.open_subscription_settings, 'document-edit-symbolic', 'repair')
        self.nodes_sub_alert = box(
            Gtk.Image(icon_name='dialog-warning-symbolic'),
            box(self.nodes_alert_title, self.nodes_alert_detail, spacing=3, hexpand=True),
            box(self.nodes_alert_check_btn, self.nodes_alert_replace_btn, vertical=False, spacing=8, valign=Gtk.Align.CENTER),
            vertical=False, spacing=12, css_classes=['alert-banner'],
        )
        self.nodes_sub_alert.set_visible(False)
        page.append(self.nodes_sub_alert)
        self.node_list = Gtk.ListBox(css_classes=['nodes'], selection_mode=Gtk.SelectionMode.NONE)
        self.node_list.connect('row-activated', self.on_node_activated)
        page.append(self.node_list)
        self.node_empty = label('暂无节点。请先开启代理；首次使用请到“工具与设置”配置订阅。', 'detail', True)
        page.append(self.node_empty)

    def _logs_page(self):
        page = self._page('logs', '实时日志', '服务日志与操作结果集中查看，复制内容自动隐藏 URL 和常见凭据字段。')
        self.log_search = Gtk.SearchEntry(placeholder_text='搜索日志内容', hexpand=True)
        self.log_source = Gtk.DropDown.new_from_strings(['全部来源', '操作', 'mihomo', 'controller', 'guard', '系统'])
        self.log_level = Gtk.DropDown.new_from_strings(['全部级别', 'INFO', 'WARN', 'ERROR'])
        page.append(box(self.log_search, self.log_source, self.log_level, vertical=False, spacing=8))
        self.follow_switch = Gtk.Switch(active=True, valign=Gtk.Align.CENTER)
        self.follow_switch.connect('notify::active', self._follow_changed)
        page.append(box(label('实时跟随'), self.follow_switch,
            button('复制', self.copy_logs, 'edit-copy-symbolic'), button('导出', self.export_logs, 'document-save-symbolic'),
            button('清空视图', self.clear_logs, 'edit-clear-symbolic'), vertical=False, spacing=10))
        self.log_view = Gtk.TextView(editable=False, cursor_visible=False, monospace=True,
                                     wrap_mode=Gtk.WrapMode.WORD_CHAR, css_classes=['log-view'])
        self.log_scroll = Gtk.ScrolledWindow(child=self.log_view, vexpand=True,
                                             min_content_height=320, hscrollbar_policy=Gtk.PolicyType.NEVER)
        page.append(self.log_scroll)
        page.append(label('仅保留最近 1200 条。离开日志页或隐藏窗口会停止读取；清空视图不删除系统日志。', 'detail', True))

    def _websites_page(self):
        page = self._page('websites', '代理网站', '启用的服务共用当前节点，其他流量默认直连。')
        self.site_dirty, self.site_loading = False, False
        self.website_switches, self.website_results = {}, {}
        rows = []
        for key, title, detail in (
                ('openai', 'OpenAI / ChatGPT', '自动选节点依据 OpenAI 检测结果。'),
                ('antigravity', 'Google Antigravity', 'Google 登录与代码助手；启用后自动选节点会排除 Google 判为不支持地区的节点。'),
                ('github', 'GitHub', '代码、API、发布下载与 Pages。'),
                ('youtube', 'YouTube', '视频、图片与 Google 登录。')):
            result = label('未检测', 'detail', True)
            result.set_size_request(128, -1)
            result.set_max_width_chars(16)
            result.set_xalign(1)
            self.website_results[key] = result
            if key == 'openai':
                control = label('始终启用', 'pill')
            else:
                control = Gtk.Switch(valign=Gtk.Align.CENTER)
                control.set_tooltip_text(title + ' 使用代理')
                control.update_property([Gtk.AccessibleProperty.LABEL], [title + ' 使用代理'])
                control.connect('notify::active', self._site_edited)
                self.website_switches[key] = control
            text = box(label(title, 'section-title'), label(detail, 'detail', True), spacing=5, hexpand=True)
            if rows:
                rows.append(Gtk.Separator())
            slot = box(control, halign=Gtk.Align.END, valign=Gtk.Align.CENTER)
            slot.set_size_request(76, -1)
            control.set_halign(Gtk.Align.END)
            rows.append(box(text, result, slot, vertical=False, spacing=12))
        page.append(box(*rows, spacing=11, css_classes=['surface', 'services']))
        page.append(label('保存后对新连接生效。启用 Antigravity 后请重启应用。它与 YouTube 共用 Google 登录域名。',
                          'detail', True))
        self.website_domains = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True,
                                           top_margin=12, bottom_margin=12, left_margin=12, right_margin=12)
        self.website_domains.set_tooltip_text('每行一个公开域名或网址，自动提取域名；公司内网请填下方直连名单')
        self.website_domains.update_property([Gtk.AccessibleProperty.LABEL], ['自定义代理域名，每行一个'])
        self.website_domains.get_buffer().connect('changed', self._site_edited)
        page.append(card('自定义代理网站', 'document-edit-symbolic',
            label('这里的网站会通过当前代理节点访问，不用于公司内网。每行一个域名或完整网址；保存时仅保留域名，并匹配其子域。', 'detail', True),
            Gtk.ScrolledWindow(child=self.website_domains, min_content_height=110,
                               hscrollbar_policy=Gtk.PolicyType.NEVER),
            label('设置保存在你的用户目录，更新订阅和升级软件后继续保留。', 'detail', True)))
        self.website_direct_domains = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, monospace=True,
            top_margin=12, bottom_margin=12, left_margin=12, right_margin=12)
        self.website_direct_domains.update_property([Gtk.AccessibleProperty.LABEL], ['内网直连网站，每行一个域名或网址'])
        self.website_direct_domains.get_buffer().connect('changed', self._site_edited)
        page.append(card('内网直连网站（不走代理节点）', 'network-workgroup-symbolic',
            label('公司内网、VPN 网站填这里。每行一个域名或完整网址；也可填公司主域名以包含其子域。直连名单优先于代理名单。', 'detail', True),
            Gtk.ScrolledWindow(child=self.website_direct_domains, min_content_height=110,
                               hscrollbar_policy=Gtk.PolicyType.NEVER),
            label('直连使用本机系统 DNS，仍需连接公司网络或 VPN。若之前填在上方，请移到这里；保存后重新加载网页。', 'detail', True)))
        self.website_save = button('保存并应用', self.save_sites, 'document-save-symbolic', 'power')
        self.website_check = button('检测已启用网站', self.check_sites, 'network-transmit-symbolic')
        self.sites_message = label('', 'detail', True)
        footer = box(box(self.website_save, self.website_check, vertical=False, spacing=12),
            self.sites_message,
            label('检测只验证公开端点，不登录、不播放视频、不切换节点。自定义域名请自行访问验证。', 'detail', True),
            spacing=6, margin_start=28, margin_end=28, margin_top=10, margin_bottom=12)
        scroller = self.stack.get_child_by_name('websites')
        self.stack.remove(scroller)
        view = Adw.ToolbarView()
        view.set_content(scroller)
        view.add_bottom_bar(footer)
        self.stack.add_named(view, 'websites')
        self.reload_site_profile()

    def reload_site_profile(self):
        self.site_loading = True
        try:
            profile = runtime.website_profile()
            for key, control in self.website_switches.items():
                control.set_active(key in profile['enabled'])
            self.website_domains.get_buffer().set_text('\n'.join(profile['domains']))
            self.website_direct_domains.get_buffer().set_text('\n'.join(profile['direct_domains']))
            self.site_dirty = False
            self.sites_message.set_text('可先保存网站设置，完成订阅配置后生效。' if not ENV else '代理网站走当前节点；内网直连使用公司网络或 VPN。')
        except (OSError, ValueError):
            self.sites_message.set_text('网站设置读取失败，请检查私有配置或备份后重试。')
        finally:
            self.site_loading = False

    def _site_edited(self, *_):
        if self.site_loading:
            return
        self.site_dirty = True
        self.website_check.set_sensitive(False)
        self.sites_message.set_text('修改尚未保存。保存后再检测网站。')
        for result in self.website_results.values():
            result.set_text('未检测')

    def _openai_context(self, status=None):
        status = self.app.status if status is None else status
        return (status.get('group_now'), status.get('disk_mode'), status.get('api_mode'),
                status.get('node_check_generation'))

    def _render_openai(self, status):
        context = self._openai_context(status)
        if self.openai_cache and self.openai_cache['context'] != context:
            self.openai_cache = None
            for value in self.website_results.values():
                value.set_text('未检测')
        result = self.openai_cache if self.openai_cache and self.openai_cache['context'] == context else None
        if result is None:
            self.openai_value.set_text('未检测')
            self.openai_value.set_css_classes(['value'])
            self.openai_detail.set_text('直连模式下不检测当前代理链路' if status.get('api_mode') == 'direct'
                                       else '开启规则代理后可手动检测' if not status.get('running') else
                                       '仅手动检测，不代表账号登录或对话成功')
        else:
            self.openai_value.set_text('成功' if result['ok'] else '失败')
            self.openai_value.set_css_classes(['value', 'success' if result['ok'] else 'warning'])
            self.openai_detail.set_text(result['detail'])
        self.openai_btn.set_sensitive(not self.app.busy and status.get('running', False))
        self.openai_btn.set_tooltip_text('直连模式下已禁用当前代理链路检测；请先开启规则代理'
                                        if status.get('api_mode') == 'direct' else
                                        '通过当前规则代理链路手动检测 ChatGPT 公开端点')

    def _store_openai_result(self, result, context):
        ok = result.get('ok') is True
        detail = result.get('detail') or ('公开端点可达' if ok else '公开端点检测失败')
        self.openai_cache = {'context': context, 'ok': ok, 'detail': detail}
        self._render_openai(self.app.status)
        if context == self._openai_context():
            self.website_results['openai'].set_text(detail)

    def check_openai(self, *_):
        context = self._openai_context()

        def work():
            try:
                return runtime.check_openai()
            except Exception as exc:
                return {'ok': False, 'detail': runtime.redact(str(exc))}

        def finished(result):
            self._store_openai_result(result, context)
            self.toast('ChatGPT 公开端点检测成功' if result.get('ok') is True else 'ChatGPT 公开端点检测失败')
        self.app.task(work, finished, '正在检测 ChatGPT 公开端点…')

    def save_sites(self, *_):
        from websites import normalize
        buffer = self.website_domains.get_buffer()
        domains = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        direct_buffer = self.website_direct_domains.get_buffer()
        direct = direct_buffer.get_text(direct_buffer.get_start_iter(), direct_buffer.get_end_iter(), True)
        try:
            profile = normalize({'enabled': [k for k, c in self.website_switches.items() if c.get_active()],
                                 'domains': [line for line in domains.splitlines() if line.strip()],
                                 'direct_domains': [line for line in direct.splitlines() if line.strip()]})
        except ValueError as exc:
            self.sites_message.set_text(str(exc))
            self.toast('请检查域名格式')
            return

        def finished(result):
            self.app.record_result(result, '保存代理网站')
            if result.returncode:
                self.sites_message.set_text('保存失败，请查看日志；恢复未完成时可重新保存以重试恢复。')
                return
            self.reload_site_profile()
            details = json.loads(result.stdout)
            self.sites_message.set_text('已保存并应用到当前代理。' if details['live'] else
                                       '已保存，开启代理后生效。' if details['configured'] else '已保存，完成订阅配置后生效。')
            self.openai_cache = None
            self._render_openai(self.app.status)
            for value in self.website_results.values():
                value.set_text('未检测')
        self.app.task(lambda: runtime.save_websites(profile), finished, '正在保存代理网站…')

    def check_sites(self, *_):
        context = self._openai_context()

        def work():
            try:
                return runtime.check_websites()
            except Exception as exc:
                return {'error': runtime.redact(str(exc))}

        def finished(results):
            if 'error' in results:
                self._store_openai_result({'ok': False, 'detail': results['error']}, context)
                for value in self.website_results.values():
                    value.set_text('检测未完成')
                self.sites_message.set_text(results['error'])
                return
            if 'openai' in results:
                self._store_openai_result(results['openai'], context)
            for key, value in results.items():
                self.website_results[key].set_text(value['detail'])
            self.sites_message.set_text('检测完成。公开端点可达不代表账号登录、完整下载或视频播放一定成功。')
        for key, value in self.website_results.items():
            value.set_text('检测中…' if key == 'openai' or self.website_switches[key].get_active() else '预设未启用')
        self.app.task(work, finished, '正在检测网站公开端点…')

    def _tools_page(self):
        page = self._page('tools', '工具与设置', '订阅校验与更换、链路诊断和窗口行为。')
        self.subscription = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True, placeholder_text='输入 Clash YAML 订阅地址')
        self.subscription.connect('changed', self._subscription_edited)
        self.sub_status_heading = label('当前订阅状态', 'section-title')
        self.sub_status_heading.set_hexpand(True)
        self.sub_status_pill = label('未校验', 'pill')
        self.sub_status_pill.set_halign(Gtk.Align.END)
        self.sub_quota_bar = Gtk.ProgressBar(css_classes=['quota-bar'])
        self.sub_quota_bar.set_visible(False)
        self.sub_status_summary = label('点击“校验订阅”检查当前订阅流量额度、到期时间和可用节点数。', 'detail', True)
        self.sub_status_box = box(
            box(self.sub_status_heading, self.sub_status_pill, vertical=False, spacing=8),
            self.sub_quota_bar,
            self.sub_status_summary,
            spacing=8,
            css_classes=['sub-status-box'],
        )
        self.sub_status_box.set_visible(False)
        self.configure_btn = button('配置并开启代理', self.configure, 'network-connect-symbolic', 'power')
        self.check_sub_btn = button('校验订阅', self.on_check_subscription_clicked, 'emblem-ok-symbolic')
        self.check_sub_btn.set_tooltip_text('输入框留空时校验当前订阅额度与节点；输入新地址时仅预校验，不覆盖现有配置')
        self.refresh_sub_btn = button('更新当前订阅', self.on_refresh_subscription_clicked, 'view-refresh-symbolic')
        self.refresh_sub_btn.set_tooltip_text('重新拉取当前订阅并更新节点配置，保留代理网站和端口设置')
        self.refresh_sub_btn.set_visible(False)
        self.replace_sub_btn = button('替换订阅', self.on_replace_subscription_clicked, 'document-save-symbolic', 'power')
        self.replace_sub_btn.set_tooltip_text('校验新订阅并通过核心语法检查后，原子替换配置并重载核心')
        self.replace_sub_btn.set_visible(False)
        sub_actions = box(self.configure_btn, self.replace_sub_btn, self.check_sub_btn, self.refresh_sub_btn,
                          vertical=False, spacing=8)
        sub_actions.set_halign(Gtk.Align.START)
        self.setup_note = label('将创建用户服务、开启登录自启，并设置 GNOME HTTP/HTTPS 代理；关闭时恢复原设置。默认 OpenAI 走代理，可在“代理网站”中增加目标。', 'detail', True)
        page.append(card('订阅与代理配置', 'document-properties-symbolic', self.setup_note,
            self.sub_status_box,
            self.subscription,
            sub_actions,
            label('替换或更新订阅前会先校验 Clash YAML 与核心语法，失败时自动保留原配置。请使用你有权管理的设备和网络，并遵守组织网络政策。', 'detail', True)))
        self.desktop_switch = Gtk.Switch(active=False, valign=Gtk.Align.CENTER)
        candidates = sorted(p.name for p in Path('/usr/share/applications').glob('*.desktop')
                            if any(x in p.name.lower() for x in ('code', 'chatgpt', 'cursor', 'antigravity')))
        page.append(card('应用启动器适配（可选）', 'application-x-executable-symbolic',
            box(label('首次配置时适配下列应用'), self.desktop_switch, vertical=False),
            label('、'.join(candidates) or '未发现候选应用', 'detail', True),
            label('默认关闭；开启后备份用户启动器并加入代理变量，关闭代理会恢复。已运行应用需要重启。', 'detail', True)))
        self.diagnose_btn = button('运行链路诊断', self.diagnose, 'system-search-symbolic')
        self.upgrade_btn = button('升级内置控制器', self.upgrade_controller, 'software-update-available-symbolic')
        self.upgrade_btn.set_tooltip_text('复用已有端口与服务名，切换到当前软件包内置的路由控制器')
        self.upgrade_btn.set_visible(False)
        diag_actions = box(self.diagnose_btn, self.upgrade_btn,
                           button('恢复用户集成', self.reset_integration, 'edit-undo-symbolic'),
                           vertical=False, spacing=8)
        diag_actions.set_halign(Gtk.Align.START)
        page.append(card('诊断与排障', 'dialog-information-symbolic',
            label('检查服务、端口、订阅额度、节点与 OpenAI 连通性；结果写入实时日志。', 'detail', True),
            diag_actions))
        self.minimize_switch = Gtk.Switch(active=True, valign=Gtk.Align.CENTER)
        page.append(card('窗口行为', 'preferences-desktop-display-symbolic',
            box(label('关闭窗口时保留托盘'), self.minimize_switch, vertical=False),
            label('托盘可用时关闭窗口将隐藏到托盘；托盘不可用时会明确询问退出方式。', 'detail', True),
            button('关闭代理并退出', lambda *_: self.app.stop_and_quit(), 'application-exit-symbolic')))

    def show_page(self, name):
        self.nav.select_row(self.nav.get_row_at_index(self.pages.index(name)))

    def _page_changed(self, *_):
        if (self.stack.get_visible_child_name() == 'websites' and hasattr(self, 'website_save')
                and not self.site_dirty and not self.app.busy):
            self.reload_site_profile()
        if hasattr(self, 'follow_switch'):
            self._follow_changed()

    def _visibility_changed(self, *_):
        if hasattr(self, 'follow_switch'):
            self._follow_changed()

    def _follow_changed(self, *_):
        if self.get_visible() and self.stack.get_visible_child_name() == 'logs' and self.follow_switch.get_active():
            self.app.follower.start()
        else:
            self.app.follower.stop()

    def _render_logs(self):
        if self.stack.get_visible_child_name() != 'logs' or not self.get_visible():
            return True
        filters = (self.log_source.get_selected_item().get_string(),
                   self.log_level.get_selected_item().get_string(), self.log_search.get_text())
        revision = self.app.logs.revision
        if (revision, filters) != (self.log_revision, self.log_filters):
            self.log_revision, self.log_filters = revision, filters
            text = '\n'.join(e.line() for e in self.app.logs.snapshot(*filters))
            self.log_view.get_buffer().set_text(text or '暂无匹配日志。开启实时跟随或执行一次操作后，日志会显示在这里。')
            if self.follow_switch.get_active():
                GLib.idle_add(self._scroll_logs)
        return True

    def _scroll_logs(self):
        adjustment = self.log_scroll.get_vadjustment()
        adjustment.set_value(max(0, adjustment.get_upper() - adjustment.get_page_size()))
        return False

    def filtered_log_text(self):
        return '\n'.join(e.line() for e in self.app.logs.snapshot(
            self.log_source.get_selected_item().get_string(), self.log_level.get_selected_item().get_string(),
            self.log_search.get_text()))

    def copy_logs(self, *_):
        self.get_clipboard().set(self.filtered_log_text())
        self.toast('已复制脱敏日志')

    def export_logs(self, *_):
        dialog = Gtk.FileDialog(title='导出脱敏日志', initial_name='openai-proxy-kit.log')
        content = self.filtered_log_text()

        def saved(dlg, result):
            try:
                target = dlg.save_finish(result)
                target.replace_contents(content.encode(), None, False, Gio.FileCreateFlags.REPLACE_DESTINATION | Gio.FileCreateFlags.PRIVATE, None)
                self.toast('日志已导出')
            except GLib.Error as exc:
                if not exc.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED):
                    self.toast('导出失败，请检查目标目录权限')
        dialog.save(self, None, saved)

    def clear_logs(self, *_):
        self.app.logs.clear()
        self.toast('已清空当前视图，系统日志保留')

    def toast(self, text, timeout=5):
        toast = Adw.Toast.new(text)
        toast.set_timeout(timeout)
        self.overlay.add_toast(toast)

    def apply_status(self, status):
        phase = 'busy' if self.app.busy else status.get('phase', 'partial')
        self.state_title.set_text(self.app.busy_text if self.app.busy else STATE_LABELS[phase])
        services = status.get('services', {})
        is_direct = status.get('disk_mode') == status.get('api_mode') == 'direct'
        self.state_pill.set_text('处理中' if self.app.busy else '规则代理' if phase == 'on' else '需检查'
                                if phase == 'partial' else '直连模式' if is_direct else '已停止')
        self.state_pill.set_css_classes(['pill'] + (['success'] if phase == 'on' else ['warning'] if phase == 'partial' else []))
        self.overview_hero.set_css_classes(['surface', 'hero',
            'hero-on' if phase == 'on' else 'hero-warn' if phase == 'partial' else 'hero-off'])
        self.state_detail.set_text('正在执行操作，请稍候。' if self.app.busy else
            '完整规则代理链路已就绪；ChatGPT 公开端点需手动检测。' if phase == 'on' else
            '；'.join(status.get('issues', [])) or '服务、模式或系统代理状态不一致，请查看日志或运行诊断。' if phase == 'partial' else
            '核心保持 direct 常驻，规则代理、系统代理和启动器注入已关闭。' if is_direct and services.get('mihomo') else
            '核心与规则代理组件已停止。需要使用规则代理时可重新开启。')
        self.power_btn.set_child(box(Gtk.Image(icon_name='system-shutdown-symbolic'),
            Gtk.Label(label='关闭代理' if status.get('phase') in ('on', 'partial') else '开启代理'), vertical=False, spacing=8))
        self.power_btn.set_sensitive(not self.app.busy and status.get('installed', False))
        self.repair_btn.set_visible(phase == 'partial' and not self.app.busy and status.get('installed', False))
        self.repair_btn.set_sensitive(not self.app.busy and status.get('installed', False))
        self.spinner.set_spinning(self.app.busy)
        mode = status.get('sys_proxy', 'unknown')
        self.proxy_value.set_text('规则代理' if phase == 'on' else '需要检查' if phase == 'partial' else
                                  '直连' if is_direct else '已停止')
        self.proxy_detail.set_text(
            f'磁盘/API：rule · 系统代理 127.0.0.1:{runtime.MIXED_PORT}' if phase == 'on' else
            f"磁盘：{status.get('disk_mode') or '未知'} · 运行：{status.get('api_mode') or '未知'}" if phase == 'partial' else
            '磁盘/API：direct · 系统直连，本地核心保留' if is_direct and mode == 'none' else
            '磁盘/API：direct · 保留其他系统代理配置' if is_direct else
            '核心及规则代理组件已停止')
        self.service_value.set_text('核心运行中' if services.get('mihomo') else '核心已停止')
        self.service_detail.set_text('自动切换：' + ('运行中' if services.get('controller') else '未运行') +
                                    '  ·  守护：' + ('运行中' if services.get('guard') else '未运行'))
        unreadable = services.get('mihomo') and status.get('api_available') is False
        self.current_node.set_text('节点读取失败' if unreadable else status.get('group_now') or '暂无节点')
        self.node_detail.set_text('管理 API 未返回节点列表，见上方状态说明' if unreadable else
                                  f"{len(status.get('nodes', []))} 个候选节点 · {runtime.OPENAI_GROUP}")
        self.apps_value.set_text(f"{status.get('injected', 0)} 个启动器已配置")
        self.checked.set_text('最近刷新 ' + status.get('checked_at', '—'))
        if not status.get('installed'):
            self.state_detail.set_text('首次使用请打开“工具与设置”，配置订阅后即可开启代理。')
        self.delay_btn.set_sensitive(not self.app.busy and bool(status.get('nodes')))
        installed = bool(ENV)
        self.configure_btn.set_visible(not installed)
        self.configure_btn.set_sensitive(not self.app.busy)
        self.check_sub_btn.set_sensitive(not self.app.busy)
        self.refresh_sub_btn.set_visible(installed)
        self.refresh_sub_btn.set_sensitive(not self.app.busy and installed)
        self.replace_sub_btn.set_visible(installed)
        self.replace_sub_btn.set_sensitive(not self.app.busy and installed)
        self.upgrade_btn.set_visible(installed)
        self.upgrade_btn.set_sensitive(not self.app.busy and installed)
        self.subscription.set_sensitive(not self.app.busy)
        if installed:
            self.subscription.set_property('placeholder-text', '留空校验/更新当前订阅；输入新 Clash YAML 订阅地址可预校验或替换')
            self.setup_note.set_text('可随时校验当前订阅流量额度与到期时间；若额度用尽或节点失效，可粘贴新订阅地址直接替换，原有端口与网站分流规则会保留。')
        else:
            self.configure_btn.get_child().get_last_child().set_text('配置并开启代理')
            self.subscription.set_property('placeholder-text', '输入 Clash YAML 订阅地址（http:// 或 https://）')
            self.setup_note.set_text('将创建用户服务、开启登录自启，并设置 GNOME HTTP/HTTPS 代理；关闭时恢复原设置。默认 OpenAI 走代理，可在“代理网站”中增加目标。')
        self.diagnose_btn.set_sensitive(not self.app.busy)
        self.sub_alert_check_btn.set_sensitive(not self.app.busy)
        self.sub_alert_replace_btn.set_sensitive(not self.app.busy)
        self.nodes_alert_check_btn.set_sensitive(not self.app.busy)
        self.nodes_alert_replace_btn.set_sensitive(not self.app.busy)
        self.overview_sub_btn.set_sensitive(not self.app.busy)
        self.website_save.set_sensitive(not self.app.busy)
        self.website_check.set_sensitive(not self.app.busy and not self.site_dirty and status.get('running', False))
        self.website_domains.set_editable(not self.app.busy)
        self.website_direct_domains.set_editable(not self.app.busy)
        for control in self.website_switches.values():
            control.set_sensitive(not self.app.busy)
        self._render_openai(status)
        self._render_subscription(status)
        ui = Path(ENV.get('MIHOMO_CONF_DIR', Path.home() / '.config/mihomo')) / 'ui'
        self.panel_btn.set_sensitive(not self.app.busy and bool(status.get('running')) and (ui / 'index.html').is_file())
        self._update_nodes(status)

    @staticmethod
    def _sub_presentation(report):
        if not isinstance(report, dict):
            return '未校验', ['pill'], '尚未校验订阅。点击“校验订阅”查看当前流量额度、到期时间和节点数。', None, ['quota-bar']
        state = report.get('status') or 'error'
        pill_map = {
            'ok': ('正常', ['pill', 'success'], ['quota-bar']),
            'low': ('余量偏低', ['pill', 'warning'], ['quota-bar', 'warning']),
            'exhausted': ('流量已用尽', ['pill', 'error'], ['quota-bar', 'error']),
            'expired': ('已到期', ['pill', 'error'], ['quota-bar', 'error']),
            'invalid': ('格式异常', ['pill', 'error'], ['quota-bar', 'error']),
            'error': ('拉取失败', ['pill', 'error'], ['quota-bar', 'error']),
        }
        pill_text, pill_css, bar_css = pill_map.get(state, ('异常', ['pill', 'error'], ['quota-bar', 'error']))
        summary = report.get('summary') or '订阅状态未知'
        parts = [summary]
        quota_text = report.get('quota_text') or ''
        if quota_text and quota_text not in summary and not any(k in summary for k in ('已用 ', '剩余 ')):
            parts.append('流量：' + quota_text)
        expire_text = report.get('expire_text') or ''
        if expire_text and expire_text not in summary and '到期' not in summary:
            parts.append('到期：' + expire_text)
        checked_at = report.get('checked_at')
        if checked_at:
            try:
                parts.append('校验于 ' + time.strftime('%H:%M:%S', time.localtime(checked_at)))
            except (OverflowError, OSError, ValueError):
                pass
        ratio = report.get('usage_ratio')
        if not isinstance(ratio, (int, float)):
            ratio = None
        else:
            ratio = max(0.0, min(1.0, float(ratio)))
        return pill_text, pill_css, ' · '.join(parts), ratio, bar_css

    def _render_subscription(self, status):
        installed = bool(ENV) or bool(status.get('installed'))
        cached = status.get('subscription')
        preview = self.subscription_preview
        shown = preview if preview is not None else cached
        self.sub_status_box.set_visible(installed or preview is not None)
        if preview is not None:
            self.sub_status_heading.set_text('待替换订阅预校验结果（尚未替换当前配置）' if installed else '新订阅预校验结果')
        else:
            self.sub_status_heading.set_text('当前订阅状态')
        pill_text, pill_css, detail_text, ratio, bar_css = self._sub_presentation(shown)
        self.sub_status_pill.set_text(pill_text)
        self.sub_status_pill.set_css_classes(pill_css)
        self.sub_status_summary.set_text(detail_text)
        self.sub_quota_bar.set_visible(ratio is not None)
        if ratio is not None:
            self.sub_quota_bar.set_fraction(ratio)
            self.sub_quota_bar.set_css_classes(bar_css)

        # 仪表盘摘要与异常提示横幅（仅在已安装且有异常/余量告警时显示）
        if installed and isinstance(cached, dict):
            self.overview_sub_detail.set_visible(True)
            self.overview_sub_detail.set_text(cached.get('summary') or '')
            sub_state = cached.get('status')
            alert = sub_state in ('exhausted', 'expired', 'low', 'invalid', 'error')
            self.sub_alert_box.set_visible(alert)
            if alert:
                titles = {
                    'exhausted': '订阅流量已用尽',
                    'expired': '订阅已到期',
                    'low': '订阅流量或有效期偏低',
                    'invalid': '当前订阅格式异常',
                    'error': '当前订阅校验失败',
                }
                self.sub_alert_title.set_text(titles.get(sub_state, '订阅需要检查'))
                self.sub_alert_detail.set_text(cached.get('summary') or '')
                self.sub_alert_box.set_css_classes(
                    ['alert-banner'] if sub_state == 'low' else ['alert-banner', 'alert-error']
                )
        else:
            self.sub_alert_box.set_visible(False)
            self.overview_sub_detail.set_visible(installed)
            if installed:
                self.overview_sub_detail.set_text('订阅额度尚未校验；如节点不可用可校验或更换订阅')

        self._render_nodes_alert(status)

    def _render_nodes_alert(self, status):
        cached = status.get('subscription') if isinstance(status.get('subscription'), dict) else None
        sub_state = cached.get('status') if cached else None
        generation = status.get('node_check_generation')
        batch_valid = bool(generation) and self.delay_cache.get('generation') == generation
        results = self.delay_cache.get('results', {}) if batch_valid else {}
        tested_total = len(results)
        reachable = sum(1 for item in results.values() if item.get('ok') is True)
        all_failed = tested_total > 0 and reachable == 0

        if sub_state in ('exhausted', 'expired', 'invalid', 'error'):
            self.nodes_sub_alert.set_visible(True)
            self.nodes_sub_alert.set_css_classes(['alert-banner', 'alert-error'])
            self.nodes_alert_title.set_text('当前订阅异常，节点可能不可用')
            self.nodes_alert_detail.set_text(cached.get('summary') or '请校验或更换订阅。')
        elif all_failed:
            self.nodes_sub_alert.set_visible(True)
            self.nodes_sub_alert.set_css_classes(['alert-banner'])
            self.nodes_alert_title.set_text(f'全部 {tested_total} 个候选节点均未通过检测')
            self.nodes_alert_detail.set_text('常见原因为订阅流量已用尽、套餐到期或订阅节点整体失效；建议先校验当前订阅或更换新订阅。')
        else:
            self.nodes_sub_alert.set_visible(False)

    def _subscription_edited(self, *_):
        if self.subscription_preview is not None:
            self.subscription_preview = None
            self._render_subscription(self.app.status)

    def open_subscription_settings(self, *_):
        self.show_page('tools')
        self.subscription.grab_focus()

    def _update_nodes(self, status):
        names = tuple(n for n in status.get('nodes', []) if n not in ('DIRECT', 'REJECT'))
        rows = node_rows(names, self.delay_cache, status.get('node_check_generation'),
                         self.show_all_nodes.get_active())
        visible = tuple(item['name'] for item in rows)
        count = len(node_rows(names, self.delay_cache, status.get('node_check_generation')))
        self.node_empty.set_visible(not visible)
        self.node_empty.set_text('暂无节点。请先开启代理；首次使用请到“工具与设置”配置订阅。' if not names else
                                 '暂无近期检测可达的节点。请点击“检测 ChatGPT”、勾选“查看全部节点”，或校验/更换订阅。')
        self.nodes_summary.set_text(f"{count} 个近期可达 / {len(names)} 个订阅候选 · 当前 {status.get('group_now') or '未选择'}")
        self._render_nodes_alert(status)
        if visible != self.node_names:
            self.node_names = visible
            while self.node_list.get_first_child():
                self.node_list.remove(self.node_list.get_first_child())
            self.node_rows.clear()
            for name in visible:
                title = label(name)
                title.set_ellipsize(Pango.EllipsizeMode.END)
                title.set_hexpand(True)
                title.set_tooltip_text(name)
                checked_at = label('', 'detail', True)
                chip = label('', 'pill')
                chip.set_wrap(True)
                chip.set_max_width_chars(24)
                row = Gtk.ListBoxRow(activatable=True)
                row.node_name = name
                row.set_child(box(Gtk.Image(icon_name='network-server-symbolic'),
                                  box(title, checked_at, spacing=4, hexpand=True), chip, vertical=False))
                self.node_list.append(row)
                self.node_rows[name] = (row, chip, checked_at)
        for item in rows:
            name = item['name']
            row, chip, checked_at = self.node_rows[name]
            current = name == status.get('group_now')
            text = item['state'] + (f" · {item['milliseconds']} ms" if item['ok'] else '')
            chip.set_text(('当前 · ' if current else '') + text)
            checked = time.strftime('%H:%M:%S', time.localtime(item['checked_at'])) if item['checked_at'] else '—'
            checked_at.set_text('检测于 ' + checked if item['checked_at'] else '点击“检测 ChatGPT”检查公开端点')
            chip.set_tooltip_text('检测时间：' + checked + '；耗时为两个公开端点完整检测的总耗时')
            chip.set_css_classes(['pill'] + (['success'] if item['ok'] else []))
            row.set_sensitive(not self.app.busy)

    def on_power_clicked(self, *_):
        self.app.switch(self.app.status.get('phase') not in ('on', 'partial'))

    def on_repair_clicked(self, *_):
        if self.app.busy:
            return
        def finished(result):
            self.app.record_result(result, '一键修复')
            self.toast('已修复异常状态，可重新开启代理' if result.returncode == 0 else '修复未完成，请查看实时日志')
        self.app.task(runtime.run_repair, finished, '正在一键修复异常状态…')

    def on_node_activated(self, _list, row):
        def finished(ok):
            self.toast('节点已切换' if ok else '切换失败，请查看日志')
            self.app.logs.add('操作', '节点切换' + ('成功' if ok else '失败'), 'INFO' if ok else 'ERROR')
        self.app.task(lambda: put_node(row.node_name), finished, '正在切换节点…')

    def on_delay_clicked(self, *_):
        def finished(result):
            self.delay_cache = result
            self._update_nodes(self.app.status)
            count = sum(item['ok'] is True for item in result['results'].values())
            total = len(result['results'])
            if total > 0 and count == 0:
                self.toast(f'全部 {total} 个节点检测失败，建议校验订阅额度或更换订阅', timeout=5)
            else:
                self.toast(f'ChatGPT 检测完成：{count} / {total} 个公开端点可达', timeout=2)
        self.app.task(check_nodes, finished, '正在逐节点检测 ChatGPT 公开端点…')

    def open_panel(self, *_):
        def prepare():
            try:
                return runtime.panel_connection_url(), None
            except RuntimeError as exc:
                return None, str(exc)

        def failed(message):
            self.toast(message)
            self.app.logs.add('操作', message, 'ERROR')

        def opened(source, result):
            try:
                source.launch_finish(result)
            except GLib.Error:
                # 桌面错误可能包含带认证片段的 URI，不记录异常原文。
                failed('浏览器未能打开高级管理。请检查系统默认浏览器设置后重试。')
            else:
                self.toast('已打开高级管理，正在自动连接本机。')

        def launch(result):
            url, error = result
            if error:
                failed(error)
                return
            try:
                Gtk.UriLauncher.new(url).launch(self, None, opened)
            except GLib.Error:
                failed('浏览器未能打开高级管理。请检查系统默认浏览器设置后重试。')

        self.app.task(prepare, launch, '正在连接本机高级管理…')

    def upgrade_controller(self, *_):
        self.app.task(lambda: command(['bash', str(ROOT / 'install.sh'), 'controller'], timeout=30),
                      self._configured, '正在升级内置控制器…')

    def check_current_subscription(self, *_):
        if self.app.busy:
            return
        if not ENV:
            self.toast('尚未配置订阅，请先到“工具与设置”输入订阅地址')
            return

        def finished(outcome):
            data, _result = outcome
            self.subscription_preview = None
            level = 'INFO' if data.get('ok') and data.get('status') in ('ok', 'low') else 'WARN' if data.get('ok') else 'ERROR'
            self.app.logs.add('操作', '订阅校验：' + (data.get('summary') or '完成'), level)
            self.app.status = dict(self.app.status, subscription=data)
            self._render_subscription(self.app.status)
            self.toast(data.get('summary') or '订阅校验完成', timeout=5)

        self.app.task(lambda: runtime.check_subscription(None), finished, '正在校验当前订阅额度与节点…')

    def on_check_subscription_clicked(self, *_):
        if self.app.busy:
            return
        candidate = self.subscription.get_text().strip()
        if not candidate:
            if ENV:
                self.check_current_subscription()
            else:
                self.toast('请输入 HTTP 或 HTTPS 格式的 Clash 订阅地址')
            return
        if not candidate.startswith(('https://', 'http://')):
            self.toast('请输入 HTTP 或 HTTPS 格式的 Clash 订阅地址')
            return

        def finished(outcome):
            data, _result = outcome
            self.subscription_preview = data
            level = 'INFO' if data.get('ok') and data.get('status') in ('ok', 'low') else 'WARN' if data.get('ok') else 'ERROR'
            self.app.logs.add('操作', '待替换订阅预校验：' + (data.get('summary') or '完成'), level)
            self._render_subscription(self.app.status)
            self.toast(data.get('summary') or '订阅预校验完成', timeout=5)

        self.app.task(lambda: runtime.check_subscription(candidate), finished, '正在预校验新订阅…')

    def on_refresh_subscription_clicked(self, *_):
        if self.app.busy or not ENV:
            return

        def finished(outcome):
            data, result = outcome
            if data.get('applied'):
                self.subscription_preview = None
                self.delay_cache = {}
                self.openai_cache = None
                self.app.status = dict(self.app.status, subscription=data)
                self._render_subscription(self.app.status)
                level = 'WARN' if data.get('status') in ('exhausted', 'expired', 'low') else 'INFO'
                self.app.logs.add('操作', '更新当前订阅完成：' + (data.get('summary') or ''), level)
                self.toast('订阅已更新：' + (data.get('summary') or '完成'), timeout=5)
            else:
                detail = data.get('summary') or f'更新订阅失败（退出码 {result.returncode}）'
                self.app.logs.add('操作', '更新当前订阅失败：' + detail, 'ERROR')
                self.toast('更新订阅失败，已保留原配置：' + detail, timeout=6)

        self.app.task(runtime.update_subscription, finished, '正在更新当前订阅…')

    def on_replace_subscription_clicked(self, *_):
        if self.app.busy or not ENV:
            return
        candidate = self.subscription.get_text().strip()
        if not candidate.startswith(('https://', 'http://')):
            self.toast('请先在上方输入新的 HTTP 或 HTTPS 格式 Clash 订阅地址')
            self.subscription.grab_focus()
            return
        self._execute_replace_subscription(candidate, allow_exhausted=False)

    def _execute_replace_subscription(self, candidate, allow_exhausted=False):
        def finished(outcome):
            data, result = outcome
            if data.get('needs_confirm'):
                self.subscription_preview = data
                self._render_subscription(self.app.status)
                title = '新订阅流量已用尽' if data.get('status') == 'exhausted' else '新订阅已到期'
                dialog = Adw.MessageDialog.new(
                    self, title,
                    (data.get('summary') or title) + '\n\n原配置尚未改动。确认仍要使用该订阅替换当前配置吗？',
                )
                dialog.add_response('cancel', '取消')
                dialog.add_response('replace', '仍然替换')
                dialog.set_default_response('cancel')
                dialog.set_close_response('cancel')
                dialog.set_response_appearance('replace', Adw.ResponseAppearance.DESTRUCTIVE)

                def on_response(_dialog, selected):
                    if selected == 'replace':
                        self._execute_replace_subscription(candidate, allow_exhausted=True)

                dialog.connect('response', on_response)
                dialog.present()
                return
            if data.get('applied'):
                self.subscription.set_text('')
                self.subscription_preview = None
                self.delay_cache = {}
                self.openai_cache = None
                ENV.clear()
                ENV.update(load_env())
                runtime.refresh_config()
                self.app.status = dict(self.app.status, subscription=data)
                self._render_subscription(self.app.status)
                self.app.logs.add('操作', '替换订阅完成：' + (data.get('summary') or ''), 'INFO')
                self.toast('订阅已替换并生效：' + (data.get('summary') or ''), timeout=5)
            else:
                self.subscription_preview = data
                self._render_subscription(self.app.status)
                detail = data.get('summary') or f'替换订阅失败（退出码 {result.returncode}）'
                self.app.logs.add('操作', '替换订阅失败：' + detail, 'ERROR')
                self.toast('替换失败，已保留原配置：' + detail, timeout=6)

        self.app.task(
            lambda: runtime.replace_subscription(candidate, allow_exhausted=allow_exhausted),
            finished,
            '正在校验并替换订阅…',
        )

    def configure(self, *_):
        if ENV:
            self.upgrade_controller()
            return
        subscription = self.subscription.get_text().strip()
        if not subscription.startswith(('https://', 'http://')):
            self.toast('请输入 HTTP 或 HTTPS 格式的 Clash 订阅地址')
            return
        env = dict(os.environ, SUB_URL=subscription, ASSUME_YES='1',
                   DESKTOP_INJECT='1' if self.desktop_switch.get_active() else '0')
        self.subscription.set_text('')
        self.subscription_preview = None
        self.app.task(lambda: command(['bash', str(ROOT / 'install.sh')], timeout=300, env=env),
                      self._configured, '正在配置代理…')

    def _configured(self, result):
        self.app.record_result(result, '配置')
        if result.returncode == 0:
            ENV.update(load_env())
            runtime.refresh_config()
            self.toast('配置完成')

    def reset_integration(self, *_):
        if self.app.busy:
            return
        dialog = Adw.MessageDialog.new(self, '恢复用户集成', '将关闭本工具服务、恢复系统代理与应用启动器，保留订阅配置和备份。之后可重新配置。')
        dialog.add_response('cancel', '取消')
        dialog.add_response('restore', '恢复并保留配置')
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        def response(_dialog, selected):
            if selected != 'restore':
                return
            def finished(result):
                self.app.record_result(result, '恢复用户集成')
                if result.returncode == 0:
                    runtime.refresh_config()
                    self.toast('已恢复，私有配置和备份保留')
            self.app.task(lambda: command([sys.executable, str(ROOT / 'scripts/package_cleanup.py'), '--yes', '--keep-gui'], timeout=120), finished, '正在恢复用户集成…')
        dialog.connect('response', response)
        dialog.present()

    def diagnose(self, *_):
        self.show_page('logs')
        self.app.task(lambda: command(['bash', str(ROOT / 'diagnose.sh')], timeout=120),
                      lambda result: self.app.record_result(result, '诊断'), '正在运行诊断…')

    def tray_available(self, available):
        self.tray_label.set_text('托盘已就绪 · 关闭窗口可隐藏' if available else '当前桌面无可用托盘')
        if not available and not self.get_visible():
            self.present()

    def _close_requested(self, *_):
        if self.app.busy:
            self.toast('操作进行中，完成后再关闭窗口')
            return True
        if self.app.tray.available and self.minimize_switch.get_active():
            self.set_visible(False)
            return True
        dialog = Adw.MessageDialog.new(self, '关闭控制台', '可关闭代理后退出，或保留当前代理状态仅退出界面。')
        for key, text in [('cancel', '取消'), ('keep', '保留代理并退出'), ('stop', '关闭代理并退出')]:
            dialog.add_response(key, text)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.set_response_appearance('stop', Adw.ResponseAppearance.SUGGESTED)
        dialog.connect('response', lambda _d, response: self.app.stop_and_quit() if response == 'stop'
                       else self.app.quit() if response == 'keep' else None)
        dialog.present()
        return True


class KitApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.add_main_option('logs', 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE, '打开实时日志', None)
        self.logs = LogStore()
        self.follower = LogFollower(self.logs)
        self.status = {}
        self.busy, self.refreshing, self.shutting_down = False, False, False
        self.busy_text = '正在处理…'
        self.window = None
        self.tray = Tray(self._tray_action, self._tray_available)

    def do_startup(self):
        Adw.Application.do_startup(self)
        quit_action = Gio.SimpleAction.new('quit', None)
        quit_action.connect('activate', lambda *_: self.quit())
        self.add_action(quit_action)
        self.hold()
        self.tray.start()
        self.poll = GLib.timeout_add_seconds(5, self.refresh)
        self.logs.add('操作', '控制台已启动；打开窗口不会自动开启代理')

    def do_command_line(self, cli):
        self.activate()
        if cli.get_options_dict().contains('logs'):
            self.window.show_page('logs')
        return 0

    def do_activate(self):
        if self.window is None:
            self.window = MainWindow(self)
        self.window.present()
        self.window.tray_available(self.tray.available)
        self.refresh()

    def _tray_action(self, action):
        if action in ('show', 'logs'):
            self.activate()
            if action == 'logs':
                self.window.show_page('logs')
        elif action == 'toggle':
            self.switch(self.status.get('phase') not in ('on', 'partial'))
        elif action == 'quit':
            self.stop_and_quit()

    def _tray_available(self, available):
        if self.window:
            self.window.tray_available(available)

    def refresh(self):
        if self.refreshing or self.busy or self.shutting_down:
            return True
        self.refreshing = True

        def worker():
            try:
                status = query_status()
            except Exception as exc:
                self.logs.add('系统', f'状态查询失败：{exc}', 'ERROR')
                status = dict(self.status, phase='partial', running=False)
            GLib.idle_add(self._status_ready, status)
        threading.Thread(target=worker, daemon=True).start()
        return True

    def _status_ready(self, status):
        self.refreshing = False
        if not self.shutting_down:
            self.status = status
            self._publish()
        return False

    def _publish(self):
        phase = 'busy' if self.busy else self.status.get('phase', 'off')
        self.tray.update(phase, self.busy_text if self.busy else STATE_LABELS[phase])
        if self.window:
            self.window.apply_status(self.status)

    def task(self, work, completed, title):
        if self.busy:
            return
        self.busy, self.busy_text = True, title
        self.logs.add('操作', title)
        self._publish()

        def worker():
            try:
                result, error = work(), None
            except Exception as exc:
                result, error = None, str(exc)
            GLib.idle_add(finish, result, error)

        def finish(result, error):
            self.busy = False
            if error:
                self.logs.add('操作', error, 'ERROR')
                self.window.present()
                self.window.toast('操作失败，请查看日志')
            else:
                completed(result)
            self._publish()
            self.refresh()
            return False
        threading.Thread(target=worker, daemon=True).start()

    def record_result(self, result, action):
        for line in ((result.stdout or '') + '\n' + (result.stderr or '')).splitlines():
            if line.strip():
                self.logs.add('操作', line, 'INFO' if result.returncode == 0 else 'ERROR')
        text = action + ('完成' if result.returncode == 0 else f'失败（退出码 {result.returncode}）')
        self.logs.add('操作', text, 'INFO' if result.returncode == 0 else 'ERROR')
        if self.window:
            if result.returncode:
                self.window.present()
                self.window.show_page('logs')
            self.window.toast(text)

    def switch(self, on, quitting=False):
        def finished(result):
            self.record_result(result, '开启代理' if on else '关闭代理')
            if quitting and result.returncode == 0:
                self.task(query_status, self._verify_stopped, '正在确认关闭结果…')
        self.task(lambda: run_switch(on), finished, '正在开启代理…' if on else '正在关闭代理…')

    def _verify_stopped(self, status):
        self.status = status
        services = status.get('services', {})
        residual = (services.get('controller') or services.get('guard') or
                    status.get('proxy_owned') or status.get('injected'))
        direct_idle = (services.get('mihomo') and status.get('phase') == 'off' and
                       status.get('disk_mode') == status.get('api_mode') == 'direct')
        fully_stopped = not services.get('mihomo') and status.get('phase') == 'off'
        if residual or not (direct_idle or fully_stopped):
            self.window.present()
            self.window.toast('仍有组件、模式或代理配置未关闭，请查看日志')
            self.logs.add('操作', '关闭后仍有组件、模式或代理设置残留，已取消退出', 'ERROR')
        else:
            self.quit()

    def stop_and_quit(self):
        if self.busy:
            return
        if not ENV:
            self.quit()
        else:
            self.switch(False, quitting=True)

    def do_shutdown(self):
        self.shutting_down = True
        GLib.source_remove(self.poll)
        if self.window:
            GLib.source_remove(self.window.log_timer)
        self.follower.stop()
        self.tray.close()
        Adw.Application.do_shutdown(self)


def main():
    if not Path(SWITCH_BIN).exists():
        print(f'找不到启停脚本：{SWITCH_BIN}', file=sys.stderr)
        return 1
    return KitApp().run(sys.argv)


if __name__ == '__main__':
    sys.exit(main())
