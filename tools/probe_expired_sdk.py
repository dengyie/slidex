"""真实 AliyunCaptcha SDK 本地探针：抓「活挑战」与「过期挑战」两种 DOM。

背景（2026-12-02 取证）：
  z.ai 的 initAliyunCaptcha 配置 `timeout: 1e4`（10s 挑战寿命），而调用方
  `~/.zfind/slider_remote.py` 给人工 30s 窗口 → 人工接手时挑战早已过期。
  生产截图 zai-cdp_slider_not_found_20261130_021434.png：弹窗仍在、文案
  「超时，请关闭后重试」、**无刷新按钮**（只有 X）、knob 已移除。
  SDK 源码（dynamicJS/3.29.0/pe.089.*.js）实证：
    - 超时文案 key = OVERTIME_TIP / OVERTIME_TIP_BOX
    - `overTime` 时 `nY(nq("#aliyunCaptcha-btn-refresh"))` → **刷新按钮被移除**
    - popup 模式 → 「验证超时，请关闭后重试」；embed → 「验证超时，请点击重试」
  本脚本用真实 SDK 跑出两态 DOM，供 slidex 写检测/恢复逻辑（不靠猜）。

用法：
    .venv/bin/python3 tools/probe_expired_sdk.py [--shot /tmp/sxshots/sdk.png]
"""

import asyncio
import json
import sys
from pathlib import Path

from playwright.async_api import async_playwright

SCENE_ID = "xswyjefn"      # z.ai chat.z.ai 分支 SCENE_ID（captcha-D0LVr3lQ.js）
REGION = "sgp"
PREFIX = "no8xfe"
SDK_URL = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js"

PROBE_JS = """() => {
  const vis = e => { if (!e) return false;
    const r = e.getBoundingClientRect(); const cs = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && cs.display !== 'none'
           && cs.visibility !== 'hidden'; };
  const q = s => document.querySelector(s);
  const txt = s => { const e = q(s); return e ? (e.textContent || '').trim() : null; };
  const ids = [...document.querySelectorAll('[id^="aliyunCaptcha-"]')]
    .filter(e => vis(e))
    .map(e => ({ id: e.id, text: (e.textContent || '').trim().slice(0, 50) }));
  return {
    popup_present: !!q('#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float'),
    popup_visible: vis(q('#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float')),
    knob_present: !!q('#aliyunCaptcha-sliding-slider'),
    knob_visible: vis(q('#aliyunCaptcha-sliding-slider')),
    sliding_text: txt('#aliyunCaptcha-sliding-text'),
    sliding_text_box: txt('#aliyunCaptcha-sliding-text-box'),
    error_tip: txt('#aliyunCaptcha-errorTip'),
    error_text: txt('#aliyunCaptcha-errorText'),
    captcha_text: txt('#aliyunCaptcha-captcha-text'),
    btn_refresh_present: !!q('#aliyunCaptcha-btn-refresh'),
    btn_refresh_visible: vis(q('#aliyunCaptcha-btn-refresh')),
    btn_close_present: !!q('#aliyunCaptcha-btn-close'),
    btn_close_visible: vis(q('#aliyunCaptcha-btn-close')),
    visible_ids: ids,
  };
}"""


async def main() -> int:
    shot = None
    if "--shot" in sys.argv:
        shot = sys.argv[sys.argv.index("--shot") + 1]

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context(viewport={"width": 800, "height": 513})
        # SDK 在**加载时**读 window.AliyunCaptchaConfig（region/prefix 决定
        # aliyuncs 子域）。晚设会拼出 undefined.captcha-open.aliyuncs.com → INIT_FAIL。
        await ctx.add_init_script(
            f"window.AliyunCaptchaConfig = {{region: '{REGION}', prefix: '{PREFIX}'}};"
        )
        page = await ctx.new_page()
        page.on("console", lambda m: print(f"  [console:{m.type}] {m.text[:140]}")
                if m.text.startswith("PROBE") else None)
        page.on("pageerror", lambda e: print(f"  [pageerror] {str(e)[:140]}"))

        await page.goto("https://chat.z.ai/login", wait_until="domcontentloaded")
        await page.evaluate(
            "() => { const d=document.createElement('div'); d.id='captcha-element';"
            " d.style.width='320px'; d.style.height='40px';"
            " document.body.appendChild(d); }"
        )
        await page.add_script_tag(url=SDK_URL)
        await page.wait_for_function("typeof window.initAliyunCaptcha === 'function'", timeout=20000)

        await page.evaluate(
            """(cfg) => {
              window.initAliyunCaptcha({
                SceneId: cfg.scene, mode: 'popup', element: '#captcha-element',
                slideStyle: {width: 320, height: 36},
                upLang: {cn: {
                    START_VERIFY: '点击开始验证',
                    POPUP_TITLE: '请完成安全验证',
                    SLIDE_TIP: '请按住滑块，拖动到最右边',
                    PUZZLE_TIP: '请拖动滑块完成拼图',
                    INPAINTING_TIP: '请拖动滑块还原整张图片',
                    VERIFYING: '验证中...', SUCCESS: '滑动成功!',
                    SLIDE_FAIL: '验证失败，请刷新重试',
                    CAPTCHA_FAIL: '验证失败，请重试!',
                    CONGESTION: '前方拥堵，请刷新重试',
                    CAPTCHA_COMPLETED: '滑动完成',
                    FINISH_CAPTCHA: '请先完成验证！'}},
                timeout: cfg.timeout,
                success: () => console.log('PROBE success'),
                fail: (p) => console.log('PROBE fail ' + JSON.stringify(p)),
                onError: (p) => console.log('PROBE error ' + JSON.stringify(p)),
                getInstance: (i) => { window.__inst = i; console.log('PROBE instance'); },
              });
            }""",
            {"scene": SCENE_ID, "timeout": 10000},
        )

        # 触发弹窗：走 SDK 实例 show()（z.ai 自己的代码路径也是 inst.show()；
        # SDK 不响应外部 JS click —— 0.16.4 实弹实证）。getInstance 回调是
        # 异步到达的，先等它落地再 show。
        await page.wait_for_function("!!window.__inst", timeout=15000)
        await page.evaluate("() => { try { window.__inst.show(); } catch (e) { console.log('PROBE showErr ' + e); } }")
        await page.wait_for_timeout(3500)

        live = await page.evaluate(PROBE_JS)
        print("\n=== LIVE 态 ===")
        print(json.dumps(live, ensure_ascii=False, indent=2))
        if shot:
            Path(shot).parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=shot.replace(".png", "_live.png"))

        print("\n等待挑战超时（timeout=10s）…")
        await page.wait_for_timeout(13000)
        expired = await page.evaluate(PROBE_JS)
        print("\n=== EXPIRED 态 ===")
        print(json.dumps(expired, ensure_ascii=False, indent=2))
        if shot:
            await page.screenshot(path=shot)

        Path("/tmp/sxshots/sdk_probe.json").write_text(
            json.dumps({"live": live, "expired": expired}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print("\nsaved -> /tmp/sxshots/sdk_probe.json")
        await browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
