"""AliyunCaptcha.js 2.0 智能验证 Provider——拼图（z.ai 系实测）+ 滑到底（scale）

与经典 AWSC nc 滑块（`aliyun.py`，`nc_1_*` DOM / scale 条 / /slide 校验包）是
**两个不同产品**：本 provider 面向新一代 `AliyunCaptcha.js` SDK 的弹窗——
DOM 前缀 `aliyunCaptcha-*`（window-popup / sliding-slider / img / puzzle），
成功产物是回调里的 `captchaVerifyParam`（而非 cookie），典型部署为
z.ai / zchat.z.ai 登录（场景 1nl1cfkp）。

0.16.20 起**双形态分派**（`slider_type` metadata）：
- `jigsaw-captcha-js`（弹窗里有拼图块图，z.ai）：原二次反解链不变；
- `scale`（无拼图块图 = 「按住滑块拖到最右边」，agentrouter 登录墙实锤
  track 280/knob 40）：mixin scale 分支满行程直拖，无抠图无反解——此前
  被硬编码 jigsaw 错标，抠图必炸 `bg/piece image extraction failed` →
  落 manual_wait 烧满预算（2026-12-15 生产取证三次复现）。

内化 2026-11-02 z.ai 实测（真渲染浏览器端到端拿 param，两次独立标定）：

1. **二次几何**：拼图块 CSS left = A·knob² + B·knob（`_slide_geometry`）。
   缺口→行程换算必须走反函数；1:1 拖必差 60px+。
2. **双检测器**：带 alpha 的整条拼图素材上模板匹配会出伪峰
   （`AliyunJigsawMatcher`：轮廓-边缘 × 填充-对比度）。
3. **换算链**：背景 296px 原图被拉伸到 300 CSS 宽（k≈1.0135）而拼图条 52px
   1:1；`L = imprint_x·k − bx0·piece_k` 先换 CSS 再二次反解，行程按
   `track − knob`（实测 260）夹紧。
4. **轨迹重定标必须显式**：缺口 bg px 与行程的相对差常落在 10% 以内
   （z.ai 典型 213→235 = 9.4%），任何带死区的缩放器都会静默跳过——
   本 provider 用 tolerance=0 显式重定标（review 发现的致命坑）。
5. **运行时红线**：控件会话分钟级过期（陈旧弹窗拖准也 F014/Timed out，
   fresh 15-30s 正常——尽快拖）；失败（F015 位置 / F001 风控）换 cert 并
   重置/关闭弹窗——重试前必须重新武装、重新定位；拖动中途不可刷新/中断；
   判定发生在 mouseup，释放前终点 dwell；成功文案是瞬态的，必须用
   MutationObserver 在拖拽前挂好（否则弹窗关闭后无从判定）。

两条使用路径：
- `SliderSolver` 通用链路（mixin 驱动）：detect→…→perform_slide→get_result，
  适用宿主页面自己弹出控件、成功后落 cookie 的普通 web 登录。
- `acquire_verify_param()` 一站式 API：本 provider 自行武装全新控件（注入
  holder/button + initAliyunCaptcha + show）、检测、拖拽、捕获 param，失败
  自动重试（重武装）。适用 API 登录类集成（拿到 param 后由调用方 POST 业务端点，
  如 z.ai 的 /auths/signin）。
"""

import asyncio
import base64
import json
import random
from typing import Any, Callable, Dict, List, Optional, Tuple

import cv2
import numpy as np
from loguru import logger
from playwright.async_api import Page, Response

from slidex.providers import CaptchaProvider, ProviderElements, SolveResult
from slidex.vision.models import ChallengeType, ProviderManifest, VisionContext
from slidex._drag import (
    DragDispatchError,
    apply_end_hold_scale,
    build_drag_events,
    dispatch_drag_timeline,
)
from slidex._frames import iter_search_targets, wait_in_targets, query_in_targets
from slidex._gestures import GesturePlan
from slidex._behavior_prep import pre_slide_warmup, hover_slider
from slidex._behavior_prep import WARMUP_ENABLED as _WARMUP_ENABLED
from slidex._humanize import gamma_intervals, maybe_overshoot_points
from slidex._image_match import AliyunJigsawMatcher, SliderImageMatcher
from slidex._slide_geometry import aliyun_jigsaw_knob_for_piece, scale_recorded_points

_KNOB = "#aliyunCaptcha-sliding-slider"
_TRACK = "#aliyunCaptcha-sliding-body"
# 背景/拼图镜像元素。新一代 SDK 有两种形态：
#   旧：#aliyunCaptcha-img 是包裹 div，真正 <img> 在其内 → `#aliyunCaptcha-img img`
#   新（2026-11 实测 chat.z.ai）：<img> 自身带 id → `img#aliyunCaptcha-img`
# 逗号取并集，两种都命中。
_BG_IMG = "#aliyunCaptcha-img img, img#aliyunCaptcha-img"
# 2026-11-28 线上实证（z.ai，0.15.5 dump）：piece 是 <img id="aliyunCaptcha-puzzle">
# 本体（全高条带 12~82×300），不是容器内子 img——旧 selector `#aliyunCaptcha-puzzle
# img` 永远落空，query_in_targets 回退到页面级搜索时抓到无信息的 12px 细条
# （1517B），双检测器在其上退化（真缺口左缘 66px 检出 163px → 上游 F015 拒绝）。
# 两种 DOM 形态都兼容：本体 img + 容器子 img。
_PIECE_IMG = "img#aliyunCaptcha-puzzle, #aliyunCaptcha-puzzle img"
_POPUP = "#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float"
_TEXT_BOX = "#aliyunCaptcha-sliding-text-box"
# 「点击开始验证」入口（rearm 用，0.16.7）：验证失败后 SDK 关弹窗，
# 重试前再点它拿全新挑战/新 cert。
_CAPTCHA_TEXT = "#aliyunCaptcha-captcha-text"
# 0.16.9：SDK 权威按钮 id（dynamicJS/3.29.0/pe.089.*.js 反编译实证）。
# 旧 _REFRESH_JS 用 `[id*="refresh" i]` 模糊匹配——能命中 #aliyunCaptcha-btn-refresh，
# 但也会误命中无关节点；精确 id 优先，模糊匹配留作兜底。
_BTN_REFRESH = "#aliyunCaptcha-btn-refresh"
_BTN_CLOSE = "#aliyunCaptcha-btn-close"

# 0.16.9：过期挑战的权威判定（SDK 源码 + 生产截图双重实证）。
#
# 根因（2026-11-30 z.ai 17 连败取证）：z.ai 的 initAliyunCaptcha 配置
# `timeout: 1e4`——**挑战会话 10s 过期**；调用方 ~/.zfind/slider_remote.py
# 给人工 30s 窗口（ZAI_SLIDER_MANUAL_WAIT），人工接手时挑战早已死。
# SDK 判定超时后（dynamicJS nQ()：`Date.now()-initialRequestTime>12e5`，
# 且 z.ai 传 timeout=1e4）：
#   - 错误文案 key = OVERTIME_TIP（popup 模式「验证超时，请关闭后重试」）
#     / OVERTIME_TIP_BOX（embed 模式「验证超时，请点击重试」）
#   - **nY(nq("#aliyunCaptcha-btn-refresh")) 把刷新按钮从 DOM 移除**
#   - knob（#aliyunCaptcha-sliding-slider）被移除（生产截图：
#     zai-cdp_slider_not_found_20261130_021434.png 显示弹窗在、图在、
#     文案「验证超时，请关闭后重试」、**无 🔄 刷新按钮**、只有 X）
#   - 只剩 #aliyunCaptcha-btn-close
#
# 于是旧流程：detect() 仍命中 popup → provider 被选中 → locate_elements()
# 抛 "slider knob not found" → _solve_with_provider 返回 False → 落 legacy
# 路径（选择器 #nc_1_n1z/.btn_slide/.sm-btn **永远匹配不到 aliyun knob**）
# → slider_wait failed reason=slider_not_found → 300s manual_wait 烧满预算。
#
# 修复：过期态必须**在 locate 之前**识别出来，走「关弹窗 → 重武装 → 新挑战」，
# 绝不徒劳拖拽、绝不落 legacy。
_EXPIRED_TIP_MARKERS = (
    "验证超时",   # OVERTIME_TIP    「验证超时，请关闭后重试」
    "超时，请",    # 生产截图口径（UI 文案可能裁掉「验证」二字）
    "请关闭后重试",
    "请点击重试",
    "timed out",
    "close and retry",
    "click to retry",
)

# 过期态快照：一次性把「弹窗在不在 / knob 在不在 / 文案 / 刷新按钮 /
# 关闭按钮 / 素材 src」读回来。单独 evaluate 一次即可拿全，避免多次
# query_selector 往返。
_EXPIRED_STATE_JS = """() => {
  const q = s => document.querySelector(s);
  const vis = e => { if (!e) return false;
    const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && cs.display !== 'none'
           && cs.visibility !== 'hidden'; };
  const txt = s => { const e = q(s); return e ? (e.textContent || '').trim() : null; };
  const bg = q('#aliyunCaptcha-img img, img#aliyunCaptcha-img');
  const popup = q('#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float');
  return {
    popup_present: !!popup,
    popup_visible: vis(popup),
    knob_present: !!q('#aliyunCaptcha-sliding-slider'),
    knob_visible: vis(q('#aliyunCaptcha-sliding-slider')),
    sliding_text: txt('#aliyunCaptcha-sliding-text'),
    sliding_text_box: txt('#aliyunCaptcha-sliding-text-box'),
    error_tip: txt('#aliyunCaptcha-errorTip'),
    captcha_text: txt('#aliyunCaptcha-captcha-text'),
    btn_refresh_present: !!q('#aliyunCaptcha-btn-refresh'),
    btn_refresh_visible: vis(q('#aliyunCaptcha-btn-refresh')),
    btn_close_present: !!q('#aliyunCaptcha-btn-close'),
    btn_close_visible: vis(q('#aliyunCaptcha-btn-close')),
    bg_src: bg ? (bg.getAttribute('src') || '') : '',
  };
}"""

# 关闭过期弹窗：点 SDK 自己的关闭按钮（#aliyunCaptcha-btn-close）。
# 不自己造遮罩/模拟 ESC——SDK 的 close 按钮带完整清理逻辑（移除弹窗 DOM、
# 复位实例），自己模拟容易留半状态弹窗（SDK 源码注释：半状态弹窗会让
# 新实例出图失败）。
_CLOSE_POPUP_JS = """() => {
  const q = s => document.querySelector(s);
  const b = q('#aliyunCaptcha-btn-close');
  if (b) { b.click(); return 'btn-close'; }
  // 兜底：弹窗级 close 类名（SDK 模板里 aliyunCaptcha-top 内的 option span）
  const alt = [...document.querySelectorAll('[id*="close" i], [class*="close" i]')]
    .filter(e => { const r = e.getBoundingClientRect();
                   return r.width > 3 && r.height > 3; })[0];
  if (alt) { alt.click(); return (alt.id || alt.className || '').toString().slice(0, 40); }
  return null;
}"""

# 0.16.4：拖拽前视口越界守卫。CDP Input.dispatchMouseEvent 的坐标是**视口坐标**，
# z.ai 登录页窄视口实证（2026-11-28）：knob 中心 y=584.9 > innerHeight=513，
# 鼠标事件落视口外 → SDK 收不到 pointerdown → piece 纹丝不动、无 verify POST、
# get_result 干等 5s 超时（表现为"solve failed error=None"的假败）。
# scrollIntoView 会连带滚动祖先滚动容器（z.ai 的 MAIN.overflow:auto），
# 滚完回读 rect 作为派发坐标；evaluate 失败静默返回 None 沿用旧坐标。
_ENSURE_KNOB_VISIBLE_JS = """() => {
  const k = document.getElementById('aliyunCaptcha-sliding-slider');
  if (!k) return null;
  const rect = () => { const r = k.getBoundingClientRect();
      return {x:r.x, y:r.y, width:r.width, height:r.height}; };
  const before = rect();
  const iw = window.innerWidth || 0, ih = window.innerHeight || 0;
  const cx = before.x + before.width / 2, cy = before.y + before.height / 2;
  const outside = !before.width || cx < 0 || cx > iw || cy < 0 || cy > ih;
  if (outside) { try { k.scrollIntoView({block:'center', inline:'center'}); } catch (e) {} }
  const after = rect();
  return {x:after.x, y:after.y, width:after.width, height:after.height,
          vw:window.innerWidth, vh:window.innerHeight, scrolled:outside};
}"""

# 0.16.7 rearm 用：点击目标越出视口时先滚进来（同视口守卫语义）。
_ENSURE_TEXT_VISIBLE_JS = """() => {
  const el = document.getElementById('aliyunCaptcha-captcha-text');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  const iw = window.innerWidth || 0, ih = window.innerHeight || 0;
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  if (r.width && cx >= 0 && cx <= iw && cy >= 0 && cy <= ih) return {scrolled: false};
  try { el.scrollIntoView({block: 'center', inline: 'center'}); } catch (e) {}
  return {scrolled: true};
}"""

# 0.16.7 检测类失败重试：弹窗内 SDK 刷新按钮（重掷素材，弹窗保持）。
# 只认 refresh 命名节点，不盲点其它 button（避免误关弹窗）。
_REFRESH_JS = """() => {
  const cands = [...document.querySelectorAll('[id*="refresh" i], [class*="refresh" i]')]
    .filter(e => { const r = e.getBoundingClientRect();
                   return r.width > 3 && r.height > 3; });
  const b = cands[0];
  if (!b) return null;
  b.click();
  return b.id || (b.className || '').toString().slice(0, 40);
}"""

_SUCCESS_PAT = ("验证通过", "验证成功", "verification success", "verified")
_FAIL_PAT = ("验证失败", "失败", "verification failed", "failed", "timed out", "再试")

# 折叠态展开：z.ai 的验证条初始文案是 "Click to start verification"，
# 点它才把 hidden 的 knob 展开成可拖滑块。返回命中的选择器（None=没点到）。
_EXPAND_JS = """() => {
  const sels = ['#aliyunCaptcha-captcha-left', '#aliyunCaptcha-start-icon',
                '.aliyunCaptcha-captcha-left', '#aliyunCaptcha-captcha-body',
                '.aliyun-captcha', '.auth-captcha-field'];
  for (const s of sels) {
    const e = document.querySelector(s);
    if (e) { e.click(); return s; }
  }
  const leaf = [...document.querySelectorAll('div,span,button,p')]
    .find(e => (e.textContent || '').trim() === 'Click to start verification'
               && e.children.length === 0);
  if (leaf) { leaf.click(); return 'text-leaf'; }
  return null;
}"""

# 取 img 的**原始渲染像素**（含 alpha），不受 CSS 尺寸与 deviceScaleFactor 影响。
# 跨域污染画布时 drawImage/toDataURL 抛错，返回 null 交由调用方兜底截图。
_CANVAS_PNG_JS = """el => {
  try {
    const w = el.naturalWidth || el.width, h = el.naturalHeight || el.height;
    if (!w || !h) return null;
    const c = document.createElement('canvas');
    c.width = w; c.height = h;
    c.getContext('2d').drawImage(el, 0, 0, w, h);
    return c.toDataURL('image/png');
  } catch (e) { return null; }
}"""

# 滑块判定的 aliyuncs 端点（VerifyIntelligentCaptcha）。字段名随版本漂移，
# 多字段尽力判定；无法解析时返回 None，不阻塞 DOM/observer 兜底。
# 0.15.3：z.ai 实证 verify 走区域子域 `captcha-open-southeast.aliyuncs.com`
# （`-verify` 分流子域），旧 pat `captcha-open.aliyuncs.com` 不匹配 → verify
# 回执从未解析，几何全对也拿不到 verdict，页面最终报「验证超时」。放宽为
# `captcha-open` 前缀通配（覆盖 open/-southeast/-verify 全部变体）。
_VERIFY_URL_PAT = ("VerifyIntelligentCaptcha", "captcha-open", "captcha.aliyuncs.com")

# 成功/失败判定注入点：宿主把 success 回调参数挂到这个 window 变量
PARAM_VAR = "__slidexCaptchaParam"
FAIL_VAR = "__slidexCaptchaFail"
VERDICT_VAR = "__slidexCaptchaVerdict"

# ── 页面内 JS（一次性武装全新控件；时序来自实测成功流）──────────────────────
_ARM_JS = """
async ({ sceneId, mode, region, prefix }) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const remove = id => { const e = document.getElementById(id); if (e) e.remove(); };
  // 旧 SDK DOM 全清（半状态弹窗会让新实例出图失败）
  ['aliyunCaptcha-mask', 'aliyunCaptcha-window-popup', 'aliyunCaptcha-window-embed',
   'slidex-cap-holder', 'slidex-cap-btn'].forEach(remove);
  const holder = document.createElement('div'); holder.id = 'slidex-cap-holder';
  const btn = document.createElement('button'); btn.id = 'slidex-cap-btn';
  btn.style.cssText = 'position:fixed;left:4px;top:4px;z-index:2147483647;width:40px;height:20px;opacity:0.01;';
  document.body.appendChild(holder); document.body.appendChild(btn);
  window.__slidexCaptchaParam = null; window.__slidexCaptchaFail = null;
  window.__slidexCaptchaVerdict = null;
  window.__slidexCaptchaVerdictBase = 0;
  window.initAliyunCaptcha({
    SceneId: sceneId, mode: mode, element: '#slidex-cap-holder', button: '#slidex-cap-btn',
    getInstance: i => { window.__slidexCaptchaInst = i; },
    success: p => { window.__slidexCaptchaParam = (typeof p === 'string') ? p : ((p && p.captchaVerifyParam) || null);
                    window.__slidexCaptchaParamAt = Date.now(); },
    fail: e => { window.__slidexCaptchaFail = { code: (e && e.verifyCode) || null,
                                                msg: (e && e.verifyMsg) || null, at: Date.now() }; },
    onError: () => {}, onClose: () => {},
  });
  btn.click();
  await sleep(2600);
  try { window.__slidexCaptchaInst && window.__slidexCaptchaInst.show(); } catch (e) {}
  let knob = null;
  for (let i = 0; i < 14; i++) {
    await sleep(400);
    knob = document.getElementById('aliyunCaptcha-sliding-slider');
    if (knob && document.contains(knob) && knob.getBoundingClientRect().width > 0) break;
    if (i === 8) { try { window.__slidexCaptchaInst && window.__slidexCaptchaInst.show(); } catch (e) {} }
    knob = null;
  }
  if (!knob) return { ok: false, err: 'popup not visible' };
  await sleep(600);
  const bgImg = [...document.querySelectorAll('img')].find(i => /^data:image\\/png/.test(i.src) && (i.naturalWidth || 0) >= 200);
  const pzImg = [...document.querySelectorAll('img')].find(i => { const w = i.naturalWidth || 0; return /^data:image\\/png/.test(i.src) && w >= 40 && w <= 80; });
  if (!bgImg || !pzImg) return { ok: false, err: 'images not ready' };
  const box = el => { const b = el.getBoundingClientRect();
    return [Math.round(b.left * 100) / 100, Math.round(b.top * 100) / 100, Math.round(b.width * 100) / 100, Math.round(b.height * 100) / 100]; };
  const track = document.getElementById('aliyunCaptcha-sliding-body');
  return { ok: true,
    cert: (document.getElementById('aliyunCaptcha-certifyId') || {}).textContent || null,
    bgBox: box(bgImg), bgNat: [bgImg.naturalWidth, bgImg.naturalHeight],
    bgData: bgImg.src, pieceBox: box(pzImg), pieceNat: [pzImg.naturalWidth, pzImg.naturalHeight],
    pieceData: pzImg.src,
    knobBox: box(knob), trackBox: track ? box(track) : null };
}
"""

# 瞬态成功/失败文案的 MutationObserver：必须在拖拽前挂好（成功后弹窗随即
# 关闭，事后轮询什么都读不到——实测教训）。
# 生命周期绑定"当前 DOM"而非"首次安装"：SDK 每轮重试都会销毁重建弹窗
# （verifyRefresh / _ARM_JS），粘性 installed 标志会让 observer 指向已脱离
# 文档的旧节点——0.6.43 review 的 P2。这里以"正在观察的节点"为幂等键：
# 节点没变直接返回，变了就断开旧的、重挂新的。
# 0.16.3 baseline：verdict 是跨 attempt 持久变量，上一轮（或手动窗口）的
# verdict=fail 会残留到本轮——z.ai 2026-11-28 实证：拖拽后 26ms 假败，实际
# 挑战已被 SDK 升级为点选（无 verify POST）。拖拽前打 baseline 时间戳，
# 判定只认 baseline 之后写入的 verdict。
_OBSERVER_JS = """
() => {
  const box = document.getElementById('aliyunCaptcha-sliding-text-box');
  if (window.__slidexCaptchaObsFor === box && window.__slidexCaptchaObsInst) return true;
  try { window.__slidexCaptchaObsInst && window.__slidexCaptchaObsInst.disconnect(); } catch (e) {}
  window.__slidexCaptchaObsFor = box || null;
  window.__slidexCaptchaObsInst = null;
  if (!box) return true;
  const classify = t => {
    const s = (t || '').trim().toLowerCase(); if (!s) return null;
    const SUCC = ['验证通过', '验证成功', 'verification success', 'verified'];
    const FAIL = ['验证失败', '失败', 'verification failed', 'failed', 'timed out', '再试'];
    if (SUCC.some(p => s.includes(p))) return 'success';
    if (FAIL.some(p => s.includes(p))) return 'fail';
    return null;
  };
  const obs = new MutationObserver(() => {
    const v = classify(box.textContent);
    if (v && !(window.__slidexCaptchaVerdict && window.__slidexCaptchaVerdict.verdict === 'success')) {
      window.__slidexCaptchaVerdict = { verdict: v, text: String(box.textContent).slice(0, 80), at: Date.now() };
    }
  });
  obs.observe(box, { childList: true, characterData: true, subtree: true });
  window.__slidexCaptchaObsInst = obs;
  return true;
}
"""

# 每轮拖拽前重置判定基准（0.16.3）。必须独立于 _OBSERVER_JS——后者以
# 被观察节点为幂等键，节点没变直接返回，无法承担"每轮重置"语义。
# 清空 verdict 防残留；写 base 时间戳防"清空后旧节点 mutation 回灌"的竞态。
_VERDICT_BASELINE_JS = """
() => {
  window.__slidexCaptchaVerdict = null;
  window.__slidexCaptchaVerdictBase = Date.now();
  return true;
}
"""

# 合成手势（无 CDP 真鼠标的嵌入式 webview 宿主用；仅真渲染浏览器可行）。
# 关键点全部来自实测：pointerdown 打在滑块中心、move 派发到 document（气泡可
# 达）、目标是"滑块 computed left"故位移 = 目标 − 当前值、拟人慢-快-慢、释放前
# dwell、每次 move 重查元素（SDK 可能重建 DOM）、结束回读落点。
# 过冲默认关闭：唯一一次端到端成功（param 280 字符）的手势是纯前进无回拉，
# 带过冲的多次尝试均 F001——不排除风控对回拉敏感，故按成功样本对齐。
# points 点表模式：传入相对位移点表时 JS 退化为按点回放（点表可由 Python 手势
# 库 generate_trajectory 生成），避免与 _gestures/_trajectory 形成双引擎漂移。
_SYNTHETIC_DRAG_JS = """
async ({ knobSel, targetLeft, stepPx, stepMs, overshoot, points }) => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const q = s => document.querySelector(s);
  const knob = q(knobSel);
  if (!knob || !document.contains(knob)) return { err: 'knob missing' };
  const kb = knob.getBoundingClientRect();
  const cur = parseFloat(getComputedStyle(knob).left) || 0;
  const disp = Math.max(0, Math.round(targetLeft - cur));
  const X0 = kb.left + kb.width / 2, Y0 = kb.top + kb.height / 2;
  const fire = (t, type, x, y, extra) => {
    const o = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y,
                screenX: x, screenY: y, button: 0, buttons: 1, view: window, detail: 1, ...extra };
    const ev = type.startsWith('pointer')
      ? new PointerEvent(type, { ...o, pointerId: 1, pointerType: 'mouse', isPrimary: true,
                                 width: 1, height: 1, pressure: type === 'pointerup' ? 0 : 0.5 })
      : new MouseEvent(type, o);
    t.dispatchEvent(ev);
  };
  fire(knob, 'pointerdown', X0, Y0);
  fire(knob, 'mousedown', X0, Y0);
  await sleep(100 + Math.random() * 60);
  const T = cur + disp;
  let seq;
  if (points && points.length) {
    // 点表回放：[[dx, dy, delayMs], ...] 相对按下点
    seq = points.map(([dx, dyOff, delay]) => [dx, dyOff || 0, delay]);
  } else {
    let d = cur; const pts = [];
    const phases = [[0.35, stepPx * 0.75], [0.75, stepPx * 1.25], [1, stepPx]];
    for (const [frac, step] of phases) {
      const upto = cur + Math.round(disp * frac);
      while (d < upto) { d = Math.min(d + step, T); pts.push(d); }
    }
    if (overshoot > 0) pts.push(T + overshoot, T - 1);
    pts.push(T, T, T);  // 终点 dwell（判定发生在 mouseup）
    seq = pts.map(dd => [dd - cur, 0, null]);
  }
  for (const [dx, dyOff, delay] of seq) {
    const live = q(knobSel);
    if (!live || !document.contains(live)) return { err: 'knob gone mid-drag', at: dx };
    const jy = Y0 + dyOff + (Math.random() - 0.5) * 2.2;
    fire(document, 'pointermove', X0 + dx, jy);
    fire(document, 'mousemove', X0 + dx, jy);
    await sleep(delay || (stepMs[0] + Math.random() * (stepMs[1] - stepMs[0])));
  }
  await sleep(110 + Math.random() * 60);
  fire(document, 'pointerup', X0 + disp, Y0, { buttons: 0 });
  const live = q(knobSel);
  if (live) fire(live, 'mouseup', X0 + disp, Y0, { buttons: 0 });
  await sleep(80);
  const pz = q('#aliyunCaptcha-puzzle');
  return { ok: true, target: Math.round(targetLeft),
           sl: live ? getComputedStyle(live).left : null,
           pz: pz ? getComputedStyle(pz).left : null };
}
"""


class AliyunCaptchaJsProvider(CaptchaProvider):
    """AliyunCaptcha.js 2.0 弹窗拼图（z.ai 登录等）"""

    name = "aliyun-captcha-js"
    description = "AliyunCaptcha.js 2.0 jigsaw popup (captchaVerifyParam)"
    manifest = ProviderManifest(
        name=name,
        version="0.2.0",
        challenge_types=[ChallengeType.SLIDER_CAPTCHA],
        contexts=[VisionContext.PLAYWRIGHT_PAGE, VisionContext.CDP],
        requires_network=False,
        produces_artifacts=["screenshot", "crop", "trajectory", "telemetry"],
    )

    def __init__(self):
        super().__init__()
        self._last_bx0: int = 0       # 最近一次 find_gap 的形状起点（几何换算用）
        self._last_gap_x: Optional[float] = None  # float 精度压痕左缘（mixin 会截成 int）
        self._last_gap_debug: Dict = {}
        self._last_upstream_code: Optional[str] = None  # R7：上游拒绝码（F001/F015）

    # ── 检测 / 定位 ────────────────────────────────────────────────────────

    async def detect(self, page: Page) -> bool:
        """主文档或 iframe 里出现 aliyunCaptcha-* DOM 即命中。"""
        self._challenge_scope = None
        try:
            targets = await iter_search_targets(page)
        except Exception as e:
            logger.debug(f"AliyunCaptchaJsProvider.detect() targets error: {e}")
            return False
        for target in targets:
            for sel in (_POPUP, _KNOB):
                try:
                    el = await target.query_selector(sel)
                except Exception:
                    el = None
                if el:
                    self._challenge_scope = target
                    return True
        return False

    def _targets(self, page: Page):
        if self._challenge_scope is not None:
            return [self._challenge_scope]
        return [page]

    async def _expand_collapsed_bar(self, targets) -> bool:
        """折叠态兜底：点验证条把它展开成可拖滑块，返回是否点到了目标。

        只点自家验证条节点，不触碰表单其它元素；附着模式（CDP）同样适用，
        因为点到的是客户端的既有页面、不改导航与状态。
        """
        clicked = await self._click_expand(targets)
        if not clicked:
            return False
        # 留一个渲染帧再让 wait_in_targets 接手（有的环境下展开有过渡动画）
        for target in targets:
            try:
                await target.wait_for_timeout(600)
                break
            except Exception:
                continue
        return True

    async def _click_expand(self, targets) -> bool:
        for target in targets:
            try:
                hit = await target.evaluate(_EXPAND_JS)
            except Exception as exc:  # noqa: BLE001 - 目标可能已 detach
                logger.debug(f"expand click failed: {exc}")
                continue
            if hit:
                logger.debug(f"expand click hit: {hit}")
                return True
        return False

    # ── 过期挑战识别与恢复（0.16.9）────────────────────────────────────────

    @staticmethod
    def _looks_expired(state: Optional[Dict[str, Any]]) -> bool:
        """过期态判定：文案命中 OVERTIME_TIP 口径，或「弹窗在 + knob 没了 + 刷新按钮也没了」。

        两条判据互补：
        - 文案判据（权威）：SDK 超时后写 OVERTIME_TIP「验证超时，请关闭后重试」。
        - 结构判据（兜底）：过期时 SDK **同时**移除 knob 与刷新按钮
          （源码 nQ(): `e && nY(nq("#aliyunCaptcha-btn-refresh"))`）。
          两条结构信号缺一不可——弹窗**刚渲染还没填 knob** 时同样「没有 knob」，
          单看 knob 会把加载中的弹窗误判成过期（那会导致误关弹窗）。
          刷新按钮在活态是常驻的（SDK 模板 eF 里就带
          `<button id="aliyunCaptcha-btn-refresh">`），只在超时时被移除，
          所以「knob 无 + 刷新无」是过期态的可靠结构指纹。
        """
        if not state:
            return False
        for key in ("sliding_text", "sliding_text_box", "error_tip", "captcha_text"):
            text = (state.get(key) or "").strip()
            if not text:
                continue
            low = text.lower()
            for marker in _EXPIRED_TIP_MARKERS:
                if marker in text or marker in low:
                    return True
        # 结构判据：弹窗可见、knob 没了、刷新按钮也没了 → 过期
        if state.get("popup_visible") and not state.get("knob_present"):
            if not state.get("btn_refresh_present"):
                # 排除「验证通过」——通过后 SDK 也会收走 knob，但文案是「验证通过」
                text = " ".join(
                    (state.get(k) or "") for k in
                    ("sliding_text", "sliding_text_box", "error_tip", "captcha_text")
                )
                if "验证通过" not in text and "verification success" not in text.lower():
                    return True
        return False

    async def read_challenge_state(self, page: Page) -> Optional[Dict[str, Any]]:
        """读一次挑战态快照（弹窗/knob/文案/按钮/素材 src）。"""
        targets = self._targets(page)
        for target in targets:
            try:
                state = await target.evaluate(_EXPIRED_STATE_JS)
            except Exception as exc:  # noqa: BLE001 - 目标可能已 detach
                logger.debug(f"[aliyun-captcha-js] state read failed: {exc}")
                continue
            if isinstance(state, dict) and state.get("popup_present"):
                return state
        return None

    async def is_expired(self, page: Page) -> bool:
        """挑战是否已过期（超时不可拖）。"""
        state = await self.read_challenge_state(page)
        expired = self._looks_expired(state)
        if expired:
            logger.warning(
                "[aliyun-captcha-js] challenge EXPIRED (overtime tip / knob removed): "
                f"text={state.get('sliding_text_box') or state.get('sliding_text')!r}"
            )
        return expired

    async def close_popup(self, page: Page) -> bool:
        """点 SDK 自己的关闭按钮关掉过期弹窗（0.16.9）。

        SDK 超时后文案就是「验证超时，请关闭后重试」——官方指引就是关掉重来。
        用 SDK 自己的 #aliyunCaptcha-btn-close（带完整清理逻辑），不自己造
        半状态弹窗（SDK 源码注释：半状态弹窗会让新实例出图失败）。
        """
        targets = self._targets(page)
        for target in targets:
            try:
                hit = await target.evaluate(_CLOSE_POPUP_JS)
            except Exception as exc:  # noqa: BLE001 - 目标可能已 detach
                logger.debug(f"[aliyun-captcha-js] close popup failed: {exc}")
                continue
            if hit:
                logger.info(f"[aliyun-captcha-js] closed expired popup via {hit}")
                return True
        logger.warning("[aliyun-captcha-js] close popup: close button not found")
        return False

    async def recover_expired(self, page: Page) -> bool:
        """过期挑战的完整恢复：关弹窗 → 重武装 → 等新挑战就位（0.16.9）。

        顺序有讲究：
        1. **不能靠刷新按钮**——SDK 超时时把 #aliyunCaptcha-btn-refresh 整个
           从 DOM 移除了（源码 nQ(): `e && nY(nq("#aliyunCaptcha-btn-refresh"))`），
           生产截图也确认过期态只有 X 没有 🔄。所以过期态的恢复入口是
           「关闭 → 重新触发」，不是「刷新重掷素材」。
        2. 关弹窗后旧 challenge scope 已 detach，必须让 rearm() 重新搜索
           （rearm 内部已做 `self._challenge_scope = None`）。
        3. rearm() 等 knob 可见**且素材 src 换新**才返回 True——knob 可见
           ≠ 素材就位（SDK 先建骨架后异步填图，拖旧图必 timeout）。

        Returns:
            True = 新挑战已就绪，可进下一轮 attempt。
            False = 无法恢复（调用方按不可重试处理，停止空转）。
        """
        try:
            await self.close_popup(page)
            # 关弹窗后给 SDK 一个渲染帧清理 DOM
            try:
                await page.wait_for_timeout(600)
            except Exception:
                pass
            if not hasattr(self, "rearm"):
                return False
            ok = await self.rearm(page)
            if ok:
                logger.info("[aliyun-captcha-js] expired challenge recovered (re-armed)")
            else:
                logger.warning("[aliyun-captcha-js] expired challenge NOT recovered (rearm failed)")
            return bool(ok)
        except Exception as e:
            logger.warning(f"[aliyun-captcha-js] recover_expired failed: {e}")
            return False

    async def locate_elements(self, page: Page) -> ProviderElements:
        targets = self._targets(page)
        if self._challenge_scope is None:
            targets = await iter_search_targets(page)

        knob, used = await wait_in_targets(targets, _KNOB, timeout=10000)
        if not knob:
            # 2026-11-24 实测 chat.z.ai：验证条处于「Click to start verification」
            # 折叠态时，knob 节点已在 DOM（class="slider-move initial"）但 hidden，
            # 等可见必然超时 —— 表现为本地库 24 次轮询全 hidden、附着模式同样
            # slider_not_found，整条注册链空转到超时。故先点开验证条再等一次。
            if await self._expand_collapsed_bar(targets):
                logger.info(
                    "aliyunCaptcha bar was collapsed (click-to-start) -> clicked, re-waiting knob"
                )
                knob, used = await wait_in_targets(targets, _KNOB, timeout=8000)
        if not knob:
            raise RuntimeError("aliyunCaptcha slider knob not found")
        scope_targets = [used] if used is not None else targets

        track, _ = await query_in_targets(scope_targets, _TRACK)
        if not track:
            track, _ = await query_in_targets(targets, _TRACK)
        bg_img, _ = await query_in_targets(scope_targets, _BG_IMG)
        piece_img, _ = await query_in_targets(scope_targets, _PIECE_IMG)

        track_box = await track.bounding_box() if track else None
        knob_box = await knob.bounding_box()
        track_width_px = int(track_box["width"]) if track_box else 300
        knob_width_px = int(knob_box["width"]) if knob_box else 40
        self._challenge_scope = used or self._challenge_scope

        # 0.16.20：滑到底（scale）形态分派——智能验证同一 SDK 有拼图/滑到底
        # 两种形态（z.ai 拼图、agentrouter 登录墙滑到底实锤：track 280/knob
        # 40、无 piece img）。判据与经典 aliyun.py 同源：无拼图块图 → scale
        # （"拖到最右边"没有缺口，抠图必炸 bg/piece extraction failed）。
        # scale 走 mixin 满行程分支（travel=轨道−knob，手势库直发），拼图
        # 走原二次反解链，z.ai 形态行为不变。
        slider_type = "jigsaw-captcha-js" if piece_img is not None else "scale"

        return ProviderElements(
            slider_btn=knob,
            slider_track=track,
            bg_img=bg_img,
            piece_img=piece_img,
            # 行程上限：滑块 computed left 最大值 = 轨道 − 滑块（实测 260）
            track_width_px=max(1, track_width_px - knob_width_px),
            metadata={
                "in_iframe": used is not None and used is not page,
                "slider_type": slider_type,
                "knob_width_px": knob_width_px,
            },
        )

    async def rearm(self, page: Page) -> bool:
        """F015 位置类失败后的重武装（attach 模式，0.16.7）。

        SDK 在 mouseup 判负后立即关闭弹窗；旧流程 attempt 2 定位不到 slider
        直接放弃 → legacy 兜底 → 300s manual wait 烧满预算（2026-11-29 实弹
        两次实证）。本方法是模块 docstring 红线「失败（F015）换 cert 并重置/
        关闭弹窗——重试前必须重新武装」在 attach 模式的落地：真实鼠标事件再点
        「点击开始验证」（SDK 不响应 JS click，0.16.4 实弹实证），必要时先
        scrollIntoView（视口守卫同语义），等新挑战 knob 可见**且素材 src
        换新**（knob 可见 ≠ 素材就位——SDK 先建骨架后异步填图，拖旧图
        实弹实证必 timeout）。

        Returns:
            True = 新挑战就绪（素材已换新，或轮询未确认时退化 settle 后，
            可进下一轮 attempt）；
            False = 无法重武装（调用方按不可重试处理，走原停止路径）。
        """
        try:
            # 弹窗已关，旧 challenge scope 可能已 detach——全部重新搜索
            self._challenge_scope = None
            targets = self._targets(page)
            start, _ = await query_in_targets(targets, _CAPTCHA_TEXT)
            if start is None:
                logger.warning("[aliyun-captcha-js] rearm: captcha-text not found")
                return False
            # 越出视口先滚进来（0.16.4 视口守卫同语义——CDP 鼠标事件
            # 落视口外 SDK 收不到）
            try:
                await start.evaluate(_ENSURE_TEXT_VISIBLE_JS)
            except Exception:
                pass  # evaluate 失败不阻断——bounding_box 仍可尝试直接点
            box = await start.bounding_box()
            if not box or box["width"] <= 0 or box["height"] <= 0:
                logger.warning("[aliyun-captcha-js] rearm: captcha-text not visible")
                return False
            # 记录旧素材 src：SDK 复用 bg/piece img 节点，src 未换时 grab 到
            # 旧图 → attempt 2 拖旧位置（0.16.7 实弹实证：rearm 后 1s grab，
            # 两次检测值逐字段相同 x=7px/smooth_conf=118.97 → 拖完无回执
            # timeout）。
            old_src = None
            old_el, _ = await query_in_targets(targets, _BG_IMG)
            if old_el is not None:
                try:
                    old_src = await old_el.get_attribute("src")
                except Exception:
                    old_src = None
            await page.mouse.click(
                box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            )
            knob, _ = await wait_in_targets(self._targets(page), _KNOB, timeout=10000)
            if not knob:
                logger.warning("[aliyun-captcha-js] rearm: knob not visible after re-trigger")
                return False
            # 等素材真正换新（新挑战 = 新 dataurl/URL），最多 8s。knob 可见 ≠
            # 素材就位——SDK 先建弹窗骨架后异步填图。
            fresh = False
            for _ in range(16):
                el, _ = await query_in_targets(self._targets(page), _BG_IMG)
                if el is not None:
                    try:
                        src = await el.get_attribute("src")
                        if src and src != old_src:
                            fresh = True
                            break
                    except Exception:
                        pass  # 节点瞬时 detach，下一轮再取
                await asyncio.sleep(0.5)
            if fresh:
                logger.info("[aliyun-captcha-js] rearm ok: fresh challenge armed for retry")
                return True
            # src 轮询未确认（DOM 形态差异 / 素材恰好复用同图）——退化固定
            # settle。宁可慢一拍，不可拖旧图。
            await asyncio.sleep(2.0)
            logger.info("[aliyun-captcha-js] rearm ok (material refresh unconfirmed, settle 2s)")
            return True
        except Exception as e:
            logger.warning(f"[aliyun-captcha-js] rearm failed: {e}")
            return False

    async def refresh_challenge(self, page: Page) -> bool:
        """弹窗内点 SDK 刷新按钮重掷素材（检测类失败重试用，0.16.7）。

        检测拿不到可用行程（gap=0 → travel=0 等）时弹窗仍开着——同一素材
        重检测只会复刻同一结果。点 SDK 刷新按钮（真实按钮节点，JS click
        对 refresh 生效——0.14.4 实测先例）换新素材，比关弹窗+重武装快。
        Returns True = 素材已换新（bg img src 变化确认）。
        """
        try:
            targets = self._targets(page)
            old_el, _ = await query_in_targets(targets, _BG_IMG)
            old_src = None
            if old_el is not None:
                try:
                    old_src = await old_el.get_attribute("src")
                except Exception:
                    old_src = None
            if not await self._click_refresh(targets):
                logger.warning("[aliyun-captcha-js] refresh: refresh button not found")
                return False
            for _ in range(12):  # ≤6s 等素材换新
                el, _ = await query_in_targets(targets, _BG_IMG)
                if el is not None:
                    try:
                        src = await el.get_attribute("src")
                        if src and src != old_src:
                            logger.info("[aliyun-captcha-js] refresh ok: new material rolled")
                            return True
                    except Exception:
                        pass
                await asyncio.sleep(0.5)
            logger.warning("[aliyun-captcha-js] refresh: material src unchanged after click")
            return False
        except Exception as e:
            logger.warning(f"[aliyun-captcha-js] refresh_challenge failed: {e}")
            return False

    async def _click_refresh(self, targets) -> bool:
        for target in targets:
            try:
                hit = await target.evaluate(_REFRESH_JS)
            except Exception:  # noqa: BLE001 - 目标可能已 detach
                continue
            if hit:
                return True
        return False

    async def extract_images(
        self, page: Page, elements: ProviderElements
    ) -> Tuple[bytes, bytes]:
        """提取背景/拼图原图，并把几何换算链所需尺寸写进 metadata。

        data:URL 优先（原尺寸、带 alpha——双检测器的前提）；截图兜底会丢
        alpha，find_gap 自行回落经典模板匹配（近似语义）。

        2026-11-24 站上实证：`src` 偶发不是 data: URL 时直接落到
        `el.screenshot()`，截的是**合成后**的像素——alpha 全不透明、且尺寸随
        deviceScaleFactor 放大（piece 3~5KB → 14~34KB，bg 15万 → 27万字节），
        轮廓检测直接弃权 → `gap x=0, travel=0` → 整轮必失败。故补两级保真兜底：
        先按 URL 取原始字节（HTTP 缓存原图，alpha 完整），再退 canvas
        `drawImage`+`toDataURL`（浏览器侧原像素，不吃 CSS 尺寸/DSF）。
        每张图的来源写进 metadata（`{key}_src`），下轮失败可直接定位退化点。
        """
        meta = elements.metadata

        async def _grab(el, key: str) -> Optional[bytes]:
            if el is None:
                return None
            src = await el.get_attribute("src")
            data = None
            origin = None
            if src and src.startswith("data:image"):
                try:
                    data = base64.b64decode(src.split(",", 1)[1])
                    origin = "dataurl"
                except Exception:
                    data = None
            if data is None and src and src.startswith(("http://", "https://")):
                # 原图二进制：PNG 自带 alpha，且不随页面缩放/DSF 变形
                try:
                    resp = await page.request.get(src)
                    if resp.ok:
                        body = await resp.body()
                        if body:
                            data = body
                            origin = "urlbytes"
                except Exception:
                    data = None
            if data is None:
                # canvas 取渲染前像素（含 alpha）；跨域污染时会抛错 → 继续兜底
                try:
                    durl = await el.evaluate(_CANVAS_PNG_JS)
                    if isinstance(durl, str) and durl.startswith("data:image"):
                        data = base64.b64decode(durl.split(",", 1)[1])
                        origin = "canvas"
                except Exception:
                    data = None
            if data is None:
                try:
                    data = await el.screenshot()
                    origin = "shot"
                except Exception:
                    return None
            meta[f"{key}_src"] = origin
            # loguru 用 {} 惰性格式化；曾写成 printf 风格 %s/%d 导致参数被整体
            # 丢弃、线上看不到抽取通道与字节数（0.15.2 修复）。
            logger.info("{} image source={} bytes={}", key, origin, len(data))
            if origin == "shot":
                logger.warning("{} extract fell back to element screenshot "
                               "(alpha lost / DSF-scaled) — gap detection may degrade", key)
            try:
                box = await el.bounding_box()
                natural = await page.evaluate("el => [el.naturalWidth, el.naturalHeight]", el)
                if box and natural and natural[0]:
                    meta[f"{key}_box_w"] = float(box["width"])
                    meta[f"{key}_box_h"] = float(box["height"])
                    meta[f"{key}_nat_w"] = int(natural[0])
                    meta[f"{key}_nat_h"] = int(natural[1])
            except Exception:
                pass
            return data

        bg_bytes = await _grab(elements.bg_img, "bg")
        if bg_bytes is None and elements.slider_track is not None:
            bg_bytes = await elements.slider_track.screenshot()
        piece_bytes = await _grab(elements.piece_img, "piece")
        if bg_bytes is None or piece_bytes is None:
            raise RuntimeError("aliyunCaptcha bg/piece image extraction failed")
        return bg_bytes, piece_bytes

    # ── 缺口定位 ───────────────────────────────────────────────────────────

    async def find_gap(
        self,
        bg_bytes: bytes,
        piece_bytes: bytes,
    ) -> Tuple[Optional[int], float]:
        """双检测器定位。返回压痕左缘（背景图像素 x）与置信度。

        float 精度同步存 `self._last_gap_x`（mixin 会把 travel 截成 int，
        二次反解对 ±1px 敏感，终点换算必须用未截断值）。
        """
        gap_x, confidence, debug = AliyunJigsawMatcher.find_gap_from_bytes(
            bg_bytes, piece_bytes
        )
        self._last_gap_debug = debug
        self._last_bx0 = int(debug.get("bx0") or 0)
        if gap_x is None:
            # 无 alpha（截图兜底）或峰不孤立：回落经典 Canny+模板匹配。
            # 该匹配返回的是"模板中心"，补 −piece_w//2 对齐到"压痕左缘"语义。
            try:
                piece = cv2.imdecode(np.frombuffer(piece_bytes, np.uint8), cv2.IMREAD_COLOR)
                correction = -(piece.shape[1] // 2) if piece is not None else 0
            except Exception:
                correction = 0
            gap, conf = SliderImageMatcher.find_gap_with_confidence(
                bg_bytes, piece_bytes, offset_correction=correction
            )
            if gap is not None:
                self._last_gap_x = float(gap)
            return gap, conf
        self._last_gap_x = float(gap_x)
        return gap_x, confidence

    # ── 几何换算 ───────────────────────────────────────────────────────────

    def _knob_target(self, gap_x: float, elements: Optional[ProviderElements] = None) -> float:
        """压痕左缘（背景图像素 x，float）→ 滑块行程（CSS px，二次反解 + 夹紧）。"""
        meta = (elements.metadata or {}) if elements is not None else {}
        bg_nat = float(meta.get("bg_nat_w") or 0)
        bg_box = float(meta.get("bg_box_w") or 0)
        piece_nat = float(meta.get("piece_nat_w") or 0)
        piece_box = float(meta.get("piece_box_w") or 0)
        k = (bg_box / bg_nat) if bg_nat and bg_box else 1.0
        piece_k = (piece_box / piece_nat) if piece_nat and piece_box else 1.0
        bx0 = float(self._last_bx0)
        left_css = float(gap_x) * k - bx0 * piece_k
        target = aliyun_jigsaw_knob_for_piece(left_css)
        if elements is not None:
            target = min(target, float(elements.track_width_px))
        return max(0.0, target)

    @staticmethod
    def _rescale_points(
        points: List[Tuple[int, int, int]], gap_x: float, target: float,
        source_distance: Optional[float] = None,
    ) -> List[Tuple[float, float, float]]:
        """把为 gap_x 生成的轨迹显式重定标到 target。

        必须 tolerance=0：缺口 bg px 与行程的相对差常在 10% 以内
        （z.ai 实测 213→235 = 9.4%），带死区的缩放器会静默跳过 →
        终点差 39px 必挂 F015（review 发现的致命坑）。

        0.16.1：recorded_distance 优先用 ``source_distance``（plan 点列的
        真实终点）。human 回放终点是录制距离（容差内不缩放 ≠ travel），
        旧实现拿 travel 顶替 → factor = target/travel 但实际终点是录制
        距离 → 双重偏差（0.16.0 线上实证：136 终点 ×(179.4/128)=190.6 →
        piece 停在缺口右侧 15.6px → F015）。None（合成家族，终点==距离）
        保持旧语义。
        """
        rec = float(source_distance) if source_distance else float(gap_x or 1.0)
        scaled = scale_recorded_points(points, rec, float(target), tolerance=0.0)
        return [(x, y, delay) for (x, y, delay) in scaled]

    # ── 拖动 ───────────────────────────────────────────────────────────────

    async def _ensure_observer(self, page: Page) -> None:
        """挂/重挂瞬态文案 observer（幂等键 = 被观察节点，可安全反复调用）。

        SDK 每轮重试都会销毁重建弹窗 DOM（verifyRefresh / _ARM_JS），粘性
        installed 标志会让 observer 指向脱离文档的旧节点——0.6.43 review 的
        P2；_OBSERVER_JS 以节点身份为键自愈，因此每次拖拽前调用都是必要的。

        0.16.3：同时重置 verdict baseline——跨 attempt/手动窗口残留的 verdict
        会让 get_result 在拖后 26ms 假败（z.ai 2026-11-28 实证）。
        """
        try:
            scope = self._targets(page)[0]
            await scope.evaluate(_OBSERVER_JS)
            await scope.evaluate(_VERDICT_BASELINE_JS)
        except Exception as e:
            logger.debug(f"aliyun-captcha-js observer install failed: {e}")

    async def _ensure_knob_visible(self, page: Page) -> Optional[Dict[str, float]]:
        """0.16.4：拖拽前把 knob 滚进视口，回读最新视口坐标。

        返回 dict{x,y,width,height,vw,vh,scrolled}；evaluate 失败或元素不存在
        时返回 None（调用方沿用原坐标，静默降级）。在挑战 scope 上求值——
        attach 模式下 scope 为真实 tab 的 Page/Frame，document 可访问。
        """
        try:
            scope = self._targets(page)[0]
            info = await scope.evaluate(_ENSURE_KNOB_VISIBLE_JS)
        except Exception as e:
            logger.debug(f"[aliyun-captcha-js] viewport guard skipped: {e}")
            return None
        if not isinstance(info, dict) or not info.get("width"):
            return None
        if info.get("scrolled"):
            logger.info(
                f"[aliyun-captcha-js] knob was outside viewport "
                f"({info['vw']:.0f}x{info['vh']:.0f}) -> scrolled into view "
                f"(new y={info['y']:.1f})"
            )
            # scrollIntoView 触发的祖先滚动是同步布局；留一帧给合成层与 SDK。
            await asyncio.sleep(0.15)
        return info

    async def perform_slide(
        self,
        page: Page,
        elements: ProviderElements,
        gap_x: int,
        trajectory: List[Tuple[int, int, int]],
        cdp_session: Optional[Any] = None,
        extra_overshoot: bool = True,
        end_hold_scale: float = 1.0,
        source_distance: Optional[float] = None,
    ) -> None:
        """拖滑块到二次反解出的行程（轨迹显式重定标 gap_x→T）。

        gap_x 语义来自 find_gap（背景图像素坐标）；trajectory 是为 gap_x
        生成的相对位移轨迹——形状（hold/抖动/收尾）保留，终点重定标到 T。
        source_distance：轨迹的真实终点（human 回放 = 录制距离）；缺省按
        gap_x（合成家族终点==生成距离，旧语义）。
        """
        self.bind_response_listener(page)
        await self._ensure_observer(page)

        gap_used = float(gap_x)
        if self._last_gap_x is not None and abs(self._last_gap_x - gap_used) <= 1.0:
            gap_used = self._last_gap_x  # mixin 截断前的 float 精度
        # 0.16.20：scale 型（滑到底）1:1 直发——travel 已是轨道−knob 满行程
        # （mixin scale 分支按 bounding box 算），无缺口无二次几何；只有拼图
        # 形态才走 _knob_target 的压痕→行程反解。
        if (elements.metadata or {}).get("slider_type") == "scale":
            target = min(gap_used, float(elements.track_width_px))
            points = self._rescale_points(trajectory, gap_used, target, source_distance)
            logger.info(
                f"[aliyun-captcha-js] scale travel={target:.1f}px (src={source_distance if source_distance else '—'}) "
                f"(满行程 1:1, points={len(points)}, 终点={points[-1][0]:.1f})"
            )
        else:
            target = self._knob_target(gap_used, elements)
            points = self._rescale_points(trajectory, gap_used, target, source_distance)
            logger.info(
                f"[aliyun-captcha-js] gap_x={gap_used:.1f}px (src={source_distance if source_distance else '—'}) "
                f"→ knob target={target:.1f}px "
                f"(二次反解, points={len(points)}, 终点={points[-1][0]:.1f})"
            )

        knob_box = await elements.slider_btn.bounding_box()
        if not knob_box:
            raise RuntimeError("Cannot get aliyunCaptcha knob bounding box")
        # 0.16.4：视口越界守卫——knob 中心超出 innerWidth/innerHeight 时 CDP
        # 鼠标事件落视口外（z.ai 窄视口实证 y=584.9 > 513），SDK 收不到按下。
        guard = await self._ensure_knob_visible(page)
        if guard is not None:
            knob_box = guard  # 回读 rect 优先：scrollIntoView 后 handle 坐标可能过期
        start_x = knob_box["x"] + knob_box["width"] / 2
        start_y = knob_box["y"] + knob_box["height"] / 2

        if cdp_session is not None:
            pts_abs = [
                (start_x + float(x), start_y + float(y), float(delay or 0.0))
                for (x, y, delay) in points
            ]
            timeline = build_drag_events(
                start_x, start_y, pts_abs, extra_overshoot=bool(extra_overshoot)
            )
            apply_end_hold_scale(timeline, end_hold_scale)
            await dispatch_drag_timeline(cdp_session, timeline)
            return

        await page.mouse.move(
            start_x + random.uniform(-8, -3), start_y + random.uniform(2, 6)
        )
        await page.wait_for_timeout(random.randint(30, 80))
        await page.mouse.move(start_x, start_y)
        await page.wait_for_timeout(random.randint(20, 60))
        await page.mouse.down()

        hold_ms = 0.0
        if points and points[0][0] == 0 and points[0][1] == 0 and points[0][2] > 0:
            hold_ms = float(points[0][2])
            slide_points = points[1:]
        else:
            hold_ms = random.uniform(600, 1200)
            slide_points = points
        await page.wait_for_timeout(int(hold_ms))

        for x, y, ts_ms in slide_points:
            await page.mouse.move(start_x + x, start_y + y)
            delay = 10 if ts_ms is None else max(0.0, float(ts_ms))
            if delay:
                await page.wait_for_timeout(int(delay))

        if extra_overshoot:
            # R5 概率化过冲：内核统一抽样（30-60% 出现、幅度按路程限幅），
            # 点序 y 相对按下原点
            for tx, ty, td in maybe_overshoot_points(
                slide_points[-1][0] if slide_points else 0.0
            ):
                await page.mouse.move(start_x + float(tx), start_y + float(ty))
                await page.wait_for_timeout(int(float(td)))
        from slidex._trajectory import slide_end_hold_range

        lo, hi = slide_end_hold_range()
        scale = max(0.0, float(end_hold_scale or 1.0))
        await page.wait_for_timeout(int(random.uniform(lo, hi) * 1000 * scale))
        await page.mouse.up()

    async def perform_slide_synthetic(
        self,
        page: Page,
        elements: ProviderElements,
        knob_target: float,
        *,
        step_px: float = 5.0,
        step_ms: Tuple[float, float] = (16.0, 30.0),
        overshoot: float = 0.0,
        points: Optional[List[Tuple[float, float, float]]] = None,
    ) -> Dict:
        """页面内合成 PointerEvent/MouseEvent 手势（无 CDP 真鼠标时的兜底）。

        仅适用于**真渲染浏览器**（嵌入式 webview 等只放行 evaluate 的宿主）；
        纯 DOM 伪造环境会被风控判 bot（happy-dom 路线 2026-09 起全拒）。
        过冲默认关闭——端到端唯一成功样本是纯前进手势（见 _SYNTHETIC_DRAG_JS）。

        points: 显式相对位移点表 [[dx, dy, delay_ms], ...]（相对按下点）。传入时
            JS 退化为按点回放——点表可由 `slidex._trajectory.generate_trajectory`
            生成，让两条手势路径共享同一套 Python 生成逻辑，消除双引擎漂移；
            缺省走内置拟人节奏。返回 {ok, target, sl, pz} 供调用方核对落点。
        """
        await self._ensure_observer(page)
        return await page.evaluate(
            _SYNTHETIC_DRAG_JS,
            {
                "knobSel": _KNOB,
                "targetLeft": float(knob_target),
                "stepPx": float(step_px),
                "stepMs": [float(step_ms[0]), float(step_ms[1])],
                "overshoot": float(overshoot),
                "points": (
                    [[float(x), float(y), float(d)] for (x, y, d) in points]
                    if points else None
                ),
            },
        )

    # ── 一站式 API：武装 → 求解 → 捕获 param ──────────────────────────────

    async def acquire_verify_param(
        self,
        page: Page,
        scene_id: str,
        *,
        region: str = "cn",
        prefix: str = "no8xfe",
        mode: str = "popup",
        drag: str = "real",
        max_attempts: int = 2,
        verdict_timeout_ms: int = 10000,
        deadline_s: Optional[float] = None,
        plan_factory: Optional[Callable[[float, Optional[str]], Optional[GesturePlan]]] = None,
    ) -> Dict:
        """全链路：武装全新控件 → 提图 → 检测 → 二次反解 → 拖拽 → 捕获 param。

        适用 API 登录类集成（z.ai /auths/signin 等）：param 由本 provider
        注入的 success 回调写到 `window.__slidexCaptchaParam`。失败（F015
        位置 / F001 风控）会换 cert 并重置弹窗——每轮重试都重新武装、重新
        定位（红线：陈旧控件拖准也挂）。

        仅主文档：arm / 合成 / 真鼠标拖拽都在主文档执行（detect/locate 支持
        iframe，但本 API 不支持）；iframe 内的挑战请走 mixin 通用链路。

        Args:
            drag: "real" 走 page.mouse（CDP 可信事件）；"synthetic" 走页面内
                合成手势（嵌入式 webview 宿主）。
            plan_factory: 外置手势规划器（0.13.3，solver GestureSession 同源）。
                缺省 None 时 real 拖拽走内置三段匀速（旧路径）。提供时：gap
                定位完成后调 ``plan_factory(target_px, prev_verdict)`` 取
                GesturePlan（points 相对按下原点），经 CDP Input 流水线派发
                （build_drag_events 完整事件序：接近/按下/位移/末端握持/松键）。
                返回 None = 会话手势耗尽 → 记 NO_PLAN 并停止重试（继续打只会
                给风控追加样本）。``prev_verdict`` 是本调用内上一 attempt 的
                verdict 码（"F001"/"F015"/"ARM"/...；首个 attempt 传 None），
                由调用方映射 -1/-2 反馈语义（_gestures PACKET_MISS_CODE /
                UPSTREAM_REJECT）。跨 attempt/跨 context 的会话由调用方持有。
            deadline_s: 整体预算（秒），超时后不再开新尝试（进行中的尝试不中断）。

        单轮内的任何异常（SDK 结构变化 / mouse 不可用等）都吸收为该轮失败并
        继续重试，不会穿出循环；CancelledError 照常上抛。

        Returns:
            {"param", "verdict", "fail_code", "attempts", "target"} — param
            为 captchaVerifyParam；verdict ∈ success/fail/None；fail_code ∈
            ARM/ARM_SHAPE/NO_GAP/DRAG/EXC/DEADLINE 或上游 F 码。
        """
        result: Dict[str, Any] = {
            "param": None, "verdict": None, "fail_code": None, "attempts": 0, "target": None,
        }
        loop = asyncio.get_event_loop()
        deadline = (loop.time() + deadline_s) if deadline_s is not None else None
        for attempt in range(1, max(1, max_attempts) + 1):
            if deadline is not None and loop.time() >= deadline:
                result["fail_code"] = result["fail_code"] or "DEADLINE"
                logger.warning(
                    f"[aliyun-captcha-js] deadline {deadline_s}s reached after "
                    f"{result['attempts']} attempt(s)"
                )
                break
            result["attempts"] = attempt
            try:
                geo = await page.evaluate(
                    _ARM_JS, {"sceneId": scene_id, "mode": mode, "region": region, "prefix": prefix}
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    f"[aliyun-captcha-js] arm attempt {attempt} error: {type(e).__name__}: {e}"
                )
                result["fail_code"] = result["fail_code"] or "ARM"
                continue
            if not isinstance(geo, dict) or not geo.get("ok"):
                logger.warning(f"[aliyun-captcha-js] arm attempt {attempt} failed: {geo.get('err') if isinstance(geo, dict) else geo}")
                result["fail_code"] = result["fail_code"] or "ARM"
                continue
            bg_data, piece_data = geo.get("bgData"), geo.get("pieceData")
            if not bg_data or not piece_data or not geo.get("bgNat") or not geo.get("pieceNat"):
                logger.warning(f"[aliyun-captcha-js] attempt {attempt}: arm payload incomplete")
                result["fail_code"] = "ARM_SHAPE"
                continue
            await self._ensure_observer(page)
            try:
                bg_bytes = base64.b64decode(bg_data.split(",", 1)[1])
                piece_bytes = base64.b64decode(piece_data.split(",", 1)[1])

                gap_x, confidence, debug = AliyunJigsawMatcher.find_gap_from_bytes(bg_bytes, piece_bytes)
                self._last_gap_debug = debug
                self._last_bx0 = int(debug.get("bx0") or 0)
                if gap_x is None:
                    logger.warning(
                        f"[aliyun-captcha-js] attempt {attempt}: gap not found "
                        f"(conf={confidence:.2f}, reason={debug.get('reason')})"
                    )
                    result["fail_code"] = "NO_GAP"
                    continue
                self._last_gap_x = float(gap_x)

                track_w = float(geo["trackBox"][2]) if geo.get("trackBox") else 300.0
                knob_w = float(geo["knobBox"][2]) if geo.get("knobBox") else 40.0
                elements = ProviderElements(
                    slider_btn=None, slider_track=None, bg_img=None, piece_img=None,
                    track_width_px=max(1, int(track_w - knob_w)),
                    metadata={
                        "bg_box_w": geo["bgBox"][2], "bg_nat_w": geo["bgNat"][0],
                        "piece_box_w": geo["pieceBox"][2], "piece_nat_w": geo["pieceNat"][0],
                    },
                )
                target = self._knob_target(float(gap_x), elements)
                result["target"] = round(target, 1)
                logger.info(
                    f"[aliyun-captcha-js] attempt {attempt}: gap={gap_x}px (conf={confidence:.2f}, "
                    f"bx0={self._last_bx0}) → knob target={target:.1f}px, drag={drag}"
                )

                if drag == "synthetic":
                    drag_res = await self.perform_slide_synthetic(page, elements, target)
                    if drag_res.get("err"):
                        logger.warning(f"[aliyun-captcha-js] synthetic drag error: {drag_res}")
                        result["fail_code"] = "DRAG"
                        continue
                elif plan_factory is not None:
                    prev_verdict = result["fail_code"] if attempt > 1 else None
                    plan = plan_factory(float(target), prev_verdict)
                    if plan is None:
                        # 会话手势耗尽（家族/录制全部 consume）。继续武装+拖拽
                        # 只会向风控追加确认样本（solver R7 同款语义）——停。
                        logger.warning(
                            f"[aliyun-captcha-js] attempt {attempt}: gesture session "
                            f"exhausted — stop hammering (NO_PLAN)"
                        )
                        result["fail_code"] = result["fail_code"] or "NO_PLAN"
                        break
                    logger.info(
                        f"[aliyun-captcha-js] attempt {attempt}: plan={plan.archetype} "
                        f"steps={len(plan.points)} overshoot={plan.extra_overshoot} "
                        f"end_hold_scale={plan.end_hold_scale:.2f}"
                    )
                    try:
                        await self._dispatch_plan_cdp(page, geo, plan)
                    except DragDispatchError as e:
                        logger.warning(
                            f"[aliyun-captcha-js] attempt {attempt}: CDP dispatch "
                            f"failed: {e} — abort attempt (session may be dead)"
                        )
                        result["fail_code"] = "DRAG"
                        continue
                else:
                    drag_res = await self._drag_real(page, geo, target)
                    logger.debug(f"[aliyun-captcha-js] real drag readback: {drag_res}")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    f"[aliyun-captcha-js] attempt {attempt} error: {type(e).__name__}: {e}"
                )
                result["fail_code"] = "EXC"
                continue

            verdict = await self._wait_param_or_fail(page, verdict_timeout_ms)
            result["verdict"] = verdict.get("verdict")
            if verdict.get("param"):
                result["param"] = verdict["param"]
                result["verdict"] = "success"
                logger.success(
                    f"[aliyun-captcha-js] verify param captured "
                    f"(attempt={attempt}, len={len(verdict['param'])})"
                )
                return result
            result["fail_code"] = verdict.get("fail_code") or result["fail_code"]
            logger.warning(
                f"[aliyun-captcha-js] attempt {attempt} failed: "
                f"verdict={verdict.get('verdict')}, code={verdict.get('fail_code')}"
            )
        return result

    async def _drag_real(
        self, page: Page, geo: Dict, target: float, *, overshoot: bool = False
    ) -> Dict:
        """真鼠标拖拽（CDP 可信事件）：按下→拟人轨迹→dwell→释放→落点回读。

        过冲默认关闭：端到端唯一成功样本（synthetic，纯前进无回拉）之外，
        多次带过冲的尝试均 F001——风险未定案前对齐成功样本。返回
        {target, sl}（滑块 computed left 回读）供调用方核对：轨道被禁用或
        元素被重建时会静默拖空，只有回读能发现。
        """
        kb = geo["knobBox"]
        # 0.16.4：视口越界守卫（page.mouse 与 CDP dispatch 同源，坐标同为视口系）
        guard = await self._ensure_knob_visible(page)
        if guard is not None:
            kb = (guard["x"], guard["y"], guard["width"], guard["height"])
        start_x = kb[0] + kb[2] / 2
        start_y = kb[1] + kb[3] / 2
        await page.mouse.move(start_x + random.uniform(-8, -3), start_y + random.uniform(2, 6))
        await page.wait_for_timeout(random.randint(30, 80))
        await page.mouse.move(start_x, start_y)
        await page.wait_for_timeout(random.randint(20, 60))
        await page.mouse.down()
        await page.wait_for_timeout(int(random.uniform(600, 1200)))
        # 慢-快-慢，总时长 ~2s。0.14.0：步进间隔从 uniform 矩形直方图换成
        # gamma(shape=2.2)（右偏长尾）——uniform 是经典统计签名（14 步等宽
        # 矩形直方图一眼合成），且段内速度恒等于 step/dt（4 段匀速连段）。
        # gamma 变异系数 ~0.67，间隔自然参差，无 ≥4 步等间隔连段。
        phases = [(0.35, target * 0.75, 3.0), (0.75, target, 5.0), (1.0, target, 4.0)]
        done = 0.0
        n_moves = sum(
            max(1, int((upto - done0) / step) + 1)
            for done0, upto, step in [(0.0, target * 0.75, 3.0), (target * 0.75, target, 5.0)]
        )
        delays = iter(gamma_intervals(n_moves, 24.0))
        for frac_lo, upto, step in phases:
            while done < upto - 0.5:
                done = min(done + step, target)
                await page.mouse.move(
                    start_x + done, start_y + random.uniform(-1.1, 1.1)
                )
                await page.wait_for_timeout(int(max(8.0, next(delays))))
        if overshoot:
            await page.mouse.move(start_x + target + 2.0, start_y + random.uniform(-1.0, 1.0))
            await page.wait_for_timeout(random.randint(60, 110))
            await page.mouse.move(start_x + target - 1.0, start_y)
            await page.wait_for_timeout(random.randint(50, 90))
        await page.mouse.move(start_x + target, start_y)
        await page.wait_for_timeout(int(random.uniform(500, 800)))
        await page.mouse.up()
        sl = await page.evaluate(
            "() => { const k = document.getElementById('aliyunCaptcha-sliding-slider');"
            " return k ? getComputedStyle(k).left : null; }"
        )
        return {"target": round(float(target), 1), "sl": sl}

    async def _dispatch_plan_cdp(self, page: Page, geo: Dict, plan: GesturePlan) -> None:
        """把 GesturePlan 经 CDP Input 流水线派发（与 solver._do_slide 同管线）。

        plan.points 相对按下原点（dx, dy, delay_ms）；事件序（接近移动 → 按下
        → 位移 → [过冲] → 末端握持 → 松键）由 build_drag_events 编译，全部是
        浏览器 input 管线的可信事件。按下点带 ±2.5px 抖动（solver 同款）——
        精确中心点是统计签名。任何 send 失败 raise DragDispatchError，调用方
        不得折成 packet-miss（会锁死同一手势家族重试）。

        0.14.0 指纹加固：派发前执行行为预热（微动鼠标/滚动），使事件序列带
        「浏览 → 触达 → 按下」的人手上下文；失败静默，永不阻断求解。
        0.14.1：开关读取收口到 _behavior_prep.WARMUP_ENABLED 单一事实源——
        旧实现为读 SliderSolver.WARMUP_ENABLED 反向 import solver（函数内
        import 掩盖的 provider→solver 环依赖），已删除。
        0.14.2：预热/重取 knob 坐标在 geo["knobBox"] 消费前完成——geo 是派发
        前算好的快照，预热滚轮（±60px）在可滚动页上会让它过期（review P1，
        与 solver._do_slide 同构）。重取失败（element handle 失效/挑战刷新）
        抛 DragDispatchError，由调用方按家族语义处理，不用过期坐标硬拖。
        """
        if _WARMUP_ENABLED:
            await pre_slide_warmup(page, log_prefix="[aliyun-captcha-js] ")
        # 0.14.0：滑块 hover 触达——真人按下前光标必然到过滑块（pointerover/
        # mouseover 事件链），直接跳 bounding_box 按下是事件序列指纹。
        # 0.14.2：iframe 复用挑战 scope 查找（detect/locate 同源），主文档
        # 单查在 iframe 场景会静默 miss（review P2）。
        knob_el = None
        try:
            targets = await iter_search_targets(page)
            knob_el, _ = await query_in_targets(targets, _KNOB)
        except Exception as e:
            logger.debug(f"[aliyun-captcha-js] pre-dispatch knob re-query failed: {e}")
        await hover_slider(page, knob_el)
        kb = geo["knobBox"]
        try:
            if knob_el is not None:
                fresh = await knob_el.bounding_box()
                if fresh and fresh[2] > 0:
                    kb = (fresh["x"], fresh["y"], fresh["width"], fresh["height"])
        except Exception as e:
            raise DragDispatchError(f"knob re-box after warmup failed: {e}") from e
        # 0.16.4：视口越界守卫在 warmup 之后执行——预热滚轮（±60px）本身会
        # 改变滚动位置，守卫放前面会被自己的预热作废；放后面还能把 warmup
        # 滚出视口的 knob 拉回来。
        guard = await self._ensure_knob_visible(page)
        if guard is not None:
            kb = (guard["x"], guard["y"], guard["width"], guard["height"])
        sx = kb[0] + kb[2] / 2 + random.uniform(-2.5, 2.5)
        sy = kb[1] + kb[3] / 2 + random.uniform(-2.5, 2.5)
        pts_abs = [
            (sx + float(dx), sy + float(dy), float(delay or 0.0))
            for (dx, dy, delay) in plan.points
        ]
        timeline = build_drag_events(
            sx, sy, pts_abs, extra_overshoot=bool(plan.extra_overshoot)
        )
        apply_end_hold_scale(timeline, getattr(plan, "end_hold_scale", 1.0))
        cdp = await page.context.new_cdp_session(page)
        try:
            await dispatch_drag_timeline(cdp, timeline)
        finally:
            try:
                await cdp.detach()
            except Exception:  # noqa: BLE001 — 会话回收尽力而为
                pass

    async def _wait_param_or_fail(self, page: Page, timeout_ms: int) -> Dict:
        """轮询 param / fail / observer 判定，先到先得。"""
        deadline = asyncio.get_event_loop().time() + max(0.05, timeout_ms / 1000.0)
        while asyncio.get_event_loop().time() < deadline:
            try:
                st = await page.evaluate(
                    f"""() => ({{
                      p: window[{PARAM_VAR!r}] || null,
                      f: window[{FAIL_VAR!r}] || null,
                      v: window[{VERDICT_VAR!r}] || null,
                      base: window.__slidexCaptchaVerdictBase || 0,
                    }})"""
                )
            except Exception:
                st = {}
            if st.get("p"):
                return {"param": str(st["p"]), "verdict": "success", "fail_code": None}
            fail = st.get("f")
            if fail:
                return {"param": None, "verdict": "fail", "fail_code": fail.get("code")}
            v = st.get("v")
            # baseline 过滤（0.16.3）：丢弃上一轮残留的旧 verdict
            if v is not None and float(v.get("at") or 0) <= float(st.get("base") or 0):
                v = None
            if v and v.get("verdict") == "success":
                return {"param": None, "verdict": "success", "fail_code": None}
            if v and v.get("verdict") == "fail":
                return {"param": None, "verdict": "fail", "fail_code": "DOM"}
            await asyncio.sleep(0.15)
        return {"param": None, "verdict": None, "fail_code": None}

    async def wait_for_verify_param(
        self, page: Page, timeout_ms: int = 8000
    ) -> Optional[str]:
        """读取 `window.__slidexCaptchaParam`（本 provider 或调用方注入的
        success 回调写入）。供自行管理控件的集成单独使用。"""
        deadline = asyncio.get_event_loop().time() + max(0.05, timeout_ms / 1000.0)
        while asyncio.get_event_loop().time() < deadline:
            try:
                val = await page.evaluate(f"() => window[{PARAM_VAR!r}] || null")
            except Exception:
                val = None
            if val:
                return str(val)
            await asyncio.sleep(0.15)
        return None

    # ── 结果判定（mixin 通用链路）─────────────────────────────────────────

    async def validate_response(self, response: Response) -> Optional[bool]:
        url = response.url
        if not any(pat in url for pat in _VERIFY_URL_PAT):
            return None
        try:
            body = await response.body()
            data = json.loads(body.decode("utf-8", errors="ignore"))
            if not isinstance(data, dict):
                return None
            # R7（z.ai 2026-11-16 实证）：信封 `{success:true, verifyResult:false,
            # verifyCode:F001}` = API 受理成功、行为验证被拒——页面未放行，
            # 旧判定把它当成功造成假成功。信封内字段（含大小写/布尔变体）
            # 优先判定，且拒绝时捕获 verifyCode 供 SolveResult.upstream_code 归因。
            verify_result = None
            for key in ("verifyResult", "VerifyResult"):
                if key in data:
                    vr = data[key]
                    if isinstance(vr, bool):
                        verify_result = vr
                    elif isinstance(vr, str):
                        text0 = vr.strip().lower()
                        if text0 in ("pass", "success", "true"):
                            verify_result = True
                        elif text0 in ("fail", "failed", "false"):
                            verify_result = False
                    break
            verify_code = None
            for key in ("verifyCode", "VerifyCode"):
                if data.get(key) is not None:
                    verify_code = str(data[key])
                    break
            # 0.15.5：z.ai 线上实证（0.15.4 dump）真实信封是阿里云 API 双层结构
            # `{Code:"Success", Success:true, Result:{VerifyCode:"F015",
            # VerifyResult:false, certifyId:...}}`——行为判定在 Result 子对象里，
            # 顶层只有 API 受理状态。旧解析只查顶层 → verifyCode 永远拿不到
            # （upstream_code 归因盲区）。Result 为 dict 时下潜取嵌套字段。
            if isinstance(data.get("Result"), dict):
                nested = data["Result"]
                if verify_result is None:
                    nvr = nested.get("VerifyResult", nested.get("verifyResult"))
                    if isinstance(nvr, bool):
                        verify_result = nvr
                    elif isinstance(nvr, str):
                        text0 = nvr.strip().lower()
                        if text0 in ("pass", "success", "true"):
                            verify_result = True
                        elif text0 in ("fail", "failed", "false"):
                            verify_result = False
                if verify_code is None:
                    nc = nested.get("VerifyCode", nested.get("verifyCode"))
                    if nc is not None:
                        verify_code = str(nc)
            # 0.15.4 诊断：无论判成什么，先 dump 键名与短 body——线上曾因
            # 拒绝分支不打印信封导致 F 码归因盲区（验证失败无法区分
            # F001 风控 vs F015 位置错）。
            logger.info(
                "[aliyun-captcha-js] verify receipt keys={} body={}",
                sorted(data.keys()), body.decode("utf-8", errors="ignore")[:300],
            )
            if verify_result is False:
                if verify_code:
                    self._last_upstream_code = verify_code
                logger.warning(
                    f"[aliyun-captcha-js] verify receipt REJECTED: verifyResult=false "
                    f"code={verify_code} url={url[:120]}"
                )
                return False
            # Result 为 dict（嵌套信封）时不是字符串判定值，跳过顶层 text 判定——
            # 嵌套字段已在上面下潜提取。
            result = data.get("Result", data.get("VerifyResult"))
            if result is not None and not isinstance(result, dict):
                text = str(result).strip().lower()
                if text in ("pass", "success", "true"):
                    return True
                if text in ("fail", "failed", "false"):
                    if verify_code:
                        self._last_upstream_code = verify_code
                    logger.warning(
                        "[aliyun-captcha-js] verify receipt REJECTED: result={} "
                        "code={} url={}", result, verify_code, url[:120],
                    )
                    return False
            code = data.get("Code", data.get("code"))
            # 信封 style：Code="Success" 只说明 API 调用受理，**不是**验证放行；
            # 只有信封里 verifyResult=true（或无信封裸响应）才能判成功
            if verify_result is True and code is not None and str(code) in ("Success", "1000"):
                return True
            if "verifyResult" in data or "VerifyResult" in data:
                # 有信封但 verifyResult 既非 true 也非 false（缺省/异常值）——
                # 宁缺勿假：不受理也不成功
                return False if verify_result is None else None
            if code is not None and str(code) in ("Success", "1000"):
                # 无信封裸响应的 Code=Success：API 受理但无行为验证回执——
                # R7 宁缺勿假，不判成功（等 observer/文案通道给明确信号）
                return None
            return None
        except Exception as e:
            logger.debug(f"aliyun-captcha-js validate_response error: {e}")
            return None

    async def _dom_verdict(self, page: Page) -> Optional[bool]:
        """observer 判定优先（瞬态文案），否则直读文案条。iframe 感知。

        0.16.3：observer 的 verdict 只在 baseline 之后写入才算本轮结果——
        跨 attempt / 手动窗口残留的旧 fail 会让本轮拖拽后 26ms 假败。
        """
        scope = self._targets(page)[0]
        try:
            st = await scope.evaluate(
                f"""() => ({{
                  v: window[{VERDICT_VAR!r}] || null,
                  base: window.__slidexCaptchaVerdictBase || 0,
                  t: (document.getElementById('{_TEXT_BOX.lstrip('#')}') || {{}}).textContent || null,
                }})"""
            )
        except Exception:
            st = {}
        v = (st or {}).get("v")
        # 旧 verdict（baseline 之前写入）是上一轮的，必须丢弃。写 verdict 时
        # 带 at 时间戳（_OBSERVER_JS），无 at 的视为不合规同样丢弃。
        if v is not None:
            v_at = float(v.get("at") or 0)
            v_base = float((st or {}).get("base") or 0)
            if v_at <= v_base:
                v = None
        if v and v.get("verdict") == "success":
            return True
        if v and v.get("verdict") == "fail":
            return False
        low = str((st or {}).get("t") or "").strip().lower()
        if not low:
            return None
        if any(p in low for p in _SUCCESS_PAT):
            return True
        if any(p in low for p in _FAIL_PAT):
            return False
        return None

    async def get_result(self, page: Page, timeout_ms: int = 5000) -> SolveResult:
        """observer / 校验包响应 / 文案条 三通道判定，先到先得。

        R7 回执语义：verdict=True 只是页面内成功信号（observer/文案/校验包
        success），verified=True 才代表「上游确认放行」。三通道都没有明确
        拒绝但也没拿到放行回执时，verified=None / reason=no_receipt（宁缺
        勿假）——调用方据此区分换会话（F001 类）与重取图（F015 类）。
        """
        from slidex._cookies import select_cookies_for_url

        deadline = asyncio.get_event_loop().time() + max(0.05, timeout_ms / 1000.0)
        verdict: Optional[bool] = None
        while asyncio.get_event_loop().time() < deadline:
            if self._result is not None:
                verdict = bool(self._result)
                break
            verdict = await self._dom_verdict(page)
            if verdict is not None:
                break
            await asyncio.sleep(0.2)
        if verdict is None:
            return SolveResult(
                success=False,
                cookies=None,
                error=f"{self.name}: timeout waiting for result",
                code=-1,
                verified=None,
                upstream_code=self._last_upstream_code,
                reason="no_receipt",
            )
        cookies = await page.context.cookies()
        page_url = getattr(page, "url", "")
        if not isinstance(page_url, str):
            page_url = ""
        if verdict:
            # 页面判定成功：verified 以是否拿到上游放行回执为准。本 provider
            # 的成功判定通道（校验包 verifyResult=true / observer 文案「验证
            # 通过」）本身即上游确认；无数字码的页面成功也按 verified=True
            # 放行——上游 F 码拒绝会走 verdict=False 分支，不会到这里。
            return SolveResult(
                success=True,
                code=0,
                cookies=select_cookies_for_url(cookies, page_url),
                verified=True,
                upstream_code=self._last_upstream_code,
                reason=None,
            )
        # 有判定但无数字码：按基类约定给 1，让手势会话换家族重采样
        upstream = self._last_upstream_code
        reason = upstream if upstream else "receipt_rejected"
        return SolveResult(
            success=False,
            cookies=None,
            error=f"{self.name}: rejected (upstream_code={upstream}, reason={reason})",
            code=self._result_code if self._result_code is not None else 1,
            verified=False,
            upstream_code=upstream,
            reason=reason,
        )


__all__ = ["AliyunCaptchaJsProvider"]
