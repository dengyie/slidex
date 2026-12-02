"""复现 z.ai aliyunCaptcha 弹窗「超时，请关闭后重试」形态（2026-11-30 实弹截图）。

真实截图特征（zai-cdp_slider_not_found_20261130_021434.png）：
  - #aliyunCaptcha-window-popup 可见，图片已渲染
  - 底部文案「超时，请关闭后重试」（**knob 不存在**）
  - 右上角有刷新按钮（🔄）
  - knob #aliyunCaptcha-sliding-slider 已被 SDK 移除

对照正常态（20261129_210209.png）：knob 可见，文案「请拖动滑块还原整张图片」。

用法：
    .venv/bin/python3 tools/repro_expired_popup.py [--shot out.png]
"""
import asyncio
import sys
from pathlib import Path

from playwright.async_api import async_playwright

# 与生产同款 DOM 形态（aliyunCaptcha 2.0）：popup 容器 + img + piece + text box
# knob 元素在「超时」态下**不存在**。
EXPIRED_HTML = """
<!doctype html>
<html><head><meta charset="utf-8"><style>
  body { margin:0; font-family: system-ui, sans-serif; background:#f7f7f8; }
  #aliyunCaptcha-window-popup {
    position:absolute; left:230px; top:50px; width:320px; background:#fff;
    border-radius:8px; box-shadow:0 2px 12px rgba(0,0,0,.18); padding:12px;
  }
  #aliyunCaptcha-window-popup .head { font-size:14px; color:#333; margin-bottom:8px; }
  #aliyunCaptcha-img { width:296px; height:200px; background:#222; display:block; }
  #aliyunCaptcha-puzzle { position:absolute; left:0; top:0; display:none; }
  #aliyunCaptcha-sliding-body {
    position:relative; height:40px; margin-top:8px; background:#f0f0f0;
    border-radius:4px; display:flex; align-items:center; padding:0 8px;
    box-sizing:border-box; font-size:13px; color:#999;
  }
  #aliyunCaptcha-sliding-slider { width:40px; height:40px; background:#fff; }
  .refresh { position:absolute; right:6px; top:70px; width:24px; height:24px; }
</style></head>
<body>
  <div id="aliyunCaptcha-window-popup">
    <div class="head">请完成安全验证</div>
    <img id="aliyunCaptcha-img" alt="bg">
    <img id="aliyunCaptcha-puzzle" alt="piece">
    <div id="aliyunCaptcha-sliding-body">
      <div id="aliyunCaptcha-sliding-slider"></div>
      <span id="aliyunCaptcha-sliding-text-box">超时，请关闭后重试</span>
    </div>
    <button class="refresh" id="aliyunCaptcha-refresh" title="refresh">&#8635;</button>
  </div>
  <script>
    // 超时态：SDK 移除 knob，仅留文案 + 刷新按钮
    document.getElementById('aliyunCaptcha-sliding-slider').remove();
  </script>
</body></html>
"""

LIVE_HTML = EXPIRED_HTML.replace(
    "超时，请关闭后重试", "请拖动滑块还原整张图片"
).replace(
    "document.getElementById('aliyunCaptcha-sliding-slider').remove();", ""
)


async def _render(page, html: str):
    await page.set_content(html)


async def main() -> int:
    expired = "--live" not in sys.argv
    shot = None
    if "--shot" in sys.argv:
        shot = sys.argv[sys.argv.index("--shot") + 1]

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page(viewport={"width": 800, "height": 560})
        await _render(page, EXPIRED_HTML if expired else LIVE_HTML)

        # 复刻 provider detect()：popup 存在 → detect=True
        popup = await page.query_selector(
            "#aliyunCaptcha-window-popup, #aliyunCaptcha-window-float"
        )
        knob = await page.query_selector("#aliyunCaptcha-sliding-slider")
        text = await page.inner_text("#aliyunCaptcha-sliding-text-box")
        print(f"detect(popup present)   = {popup is not None}")
        print(f"knob present            = {knob is not None}")
        print(f"text box                = {text!r}")

        if shot:
            Path(shot).parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=shot)
            print(f"screenshot -> {shot}")

        await browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
