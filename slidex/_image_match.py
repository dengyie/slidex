#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
NoCaptcha 滑块缺口定位 - 基于 OpenCV 图像匹配
参考: GeekedTest (xKiian/GeekedTest) 的 Canny + matchTemplate 方案
"""

import cv2
import numpy as np
from typing import Dict, Optional, Tuple
from loguru import logger


class SliderImageMatcher:
    """滑块缺口图像匹配器"""

    @staticmethod
    def find_gap_position(
        background: np.ndarray,
        puzzle_piece: np.ndarray,
        offset_correction: int = 0,
    ) -> Tuple[Optional[int], float]:
        """
        使用 Canny 边缘检测 + 模板匹配定位滑块缺口位置。

        Returns:
            (gap_x, confidence) — 缺口 X 坐标和匹配置信度
            失败时返回 (None, 0.0)
        """
        try:
            if len(background.shape) == 3:
                bg_gray = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
            else:
                bg_gray = background

            if len(puzzle_piece.shape) == 3:
                piece_gray = cv2.cvtColor(puzzle_piece, cv2.COLOR_BGR2GRAY)
            else:
                piece_gray = puzzle_piece

            edge_bg = cv2.Canny(bg_gray, 100, 200)
            edge_piece = cv2.Canny(piece_gray, 100, 200)

            edge_bg_rgb = cv2.cvtColor(edge_bg, cv2.COLOR_GRAY2RGB)
            edge_piece_rgb = cv2.cvtColor(edge_piece, cv2.COLOR_GRAY2RGB)

            result = cv2.matchTemplate(
                edge_bg_rgb, edge_piece_rgb, cv2.TM_CCOEFF_NORMED
            )

            min_val, max_val, min_loc, max_loc = cv2.minMaxLoc(result)
            confidence = max_val

            if confidence < 0.3:
                logger.warning(
                    f"图像匹配置信度过低: {confidence:.2f}，可能匹配失败"
                )

            piece_h, piece_w = edge_piece.shape[:2]
            center_x = max_loc[0] + piece_w // 2
            gap_x = center_x + offset_correction

            logger.info(
                f"图像匹配结果: 中心={center_x}px, "
                f"修正后={gap_x}px, 置信度={confidence:.3f}"
            )

            return max(0, gap_x), float(confidence)

        except Exception as e:
            logger.error(f"图像匹配失败: {e}")
            return None, 0.0

    @staticmethod
    def find_gap_from_bytes(
        bg_bytes: bytes,
        piece_bytes: bytes,
        offset_correction: int = 0,
    ) -> Optional[int]:
        try:
            bg_arr = np.frombuffer(bg_bytes, np.uint8)
            bg_img = cv2.imdecode(bg_arr, cv2.IMREAD_COLOR)

            piece_arr = np.frombuffer(piece_bytes, np.uint8)
            piece_img = cv2.imdecode(piece_arr, cv2.IMREAD_COLOR)

            if bg_img is None or piece_img is None:
                logger.error("无法解码图片数据")
                return None

            gap_x, _ = SliderImageMatcher.find_gap_position(
                bg_img, piece_img, offset_correction
            )
            return gap_x
        except Exception as e:
            logger.error(f"从字节匹配失败: {e}")
            return None

    @staticmethod
    def find_gap_with_confidence(
        bg_bytes: bytes,
        piece_bytes: bytes,
        offset_correction: int = 0,
    ) -> Tuple[Optional[int], float]:
        """与 find_gap_from_bytes 相同逻辑，但同时返回匹配置信度"""
        try:
            bg_arr = np.frombuffer(bg_bytes, np.uint8)
            bg_img = cv2.imdecode(bg_arr, cv2.IMREAD_COLOR)
            piece_arr = np.frombuffer(piece_bytes, np.uint8)
            piece_img = cv2.imdecode(piece_arr, cv2.IMREAD_COLOR)
            if bg_img is None or piece_img is None:
                return None, 0.0
            return SliderImageMatcher.find_gap_position(
                bg_img, piece_img, offset_correction
            )
        except Exception as e:
            logger.error(f"find_gap_with_confidence 失败: {e}")
            return None, 0.0


# 便捷函数
def find_gap(background, puzzle_piece, offset_correction=0):
    """向后兼容：只返回 gap_x"""
    gap_x, _ = SliderImageMatcher.find_gap_position(background, puzzle_piece, offset_correction)
    return gap_x

find_gap_from_bytes = SliderImageMatcher.find_gap_from_bytes
find_gap_with_confidence = SliderImageMatcher.find_gap_with_confidence


class AliyunJigsawMatcher:
    """AliyunCaptcha.js 2.0 拼图缺口定位 — 边缘 × 对比度 × 内容 × inpaint 平滑度 四信号仲裁检测器。

    与经典 nc 拼图不同，AliyunCaptcha.js 2.0 的拼图块是带 alpha 通道的整条
    PNG（52×200，形状只占其中一小段），背景 296×200 被拉伸到 300 宽渲染。
    OpenCV 模板匹配在该素材上容易产生扁平/伪峰（z.ai 实测 2026-11-02：原始
    亮度均值会被照片亮区污染，候选区面积只有真实缺口的 1/4）。

    本检测器利用缺口的三个物理特性，不依赖模板相似度：

    1. **轮廓-边缘**：缺口在背景图上留下同形状的压痕硬边。把拼图块 alpha
       轮廓沿 x 平移，对 Sobel 梯度幅值沿轮廓积分——形状对齐时出现孤立尖峰
       （实测 174 vs 次高 111）。
    2. **填充-对比度**：缺口区域比周围亮（挖空叠白）。形状内部均值减去
       外环均值，对"照片本身亮"鲁棒（局部对比而非绝对亮度）。
    3. **内容一致**：拼图块像素本就是从缺口处抽取的素材，带 alpha 掩码的
       SQDIFF 应在真实缺口处出现强极小值（z.ai 实测 2026-11-02 复盘：亮色
       照片上"边缘+对比度"双信号仍可能选错峰——F015，第三信号提供共识）。
    4. **inpaint 平滑度（0.16.5）**：aigc「独立物品」素材的缺口是"把物品
       从背景抹除"——无压痕硬边无叠白，前三信号**全部**被外观相似区骗走
       （实证 clock 三峰 72/174/75 真值 212）。缺口处 inpaint 插值使局部
       高频塌陷，alpha 形状平移对 hf 积分的极小值即真缺口；三峰分歧且
       平滑峰独立（smooth_conf ≥ SMOOTH_CONF_MIN）时仲裁胜出。

    前三信号 min-max 归一后等权相加；置信度取峰-中位差（smooth 仲裁胜出
    时改用 hf 谷深度，见仲裁分支注释）。返回的 gap_x 是压痕左缘在背景图
    像素坐标（含 bx0 修正），由 provider 再换算 CSS 与行程。

    0.16.2 仲裁层（z.ai 2026-11-28 实证）：新一代出现"独立物品贴图"拼图
    （56×300 灯泡+手，非背景纹理拷贝）——edge/contrast 两个通道同时被照片
    纹理带偏（峰 68/27，真值 56），逐像素求和融合跟着错到 26 → F015。
    三通道峰位分歧 > AGREEMENT_TOL 时说明至少一侧被污染，逐像素求和会把
    噪声峰也加进来；此时改用三峰中位数仲裁（单侧噪声自动出局）。共识时
    （峰互相靠近）保留逐像素求和——合成夹具实证共识区中位数会偏 3px，
    求和融合的亚像素内插更准。两锚定样本 + 三合成夹具全验证。

    0.16.5 仲裁升级：0.16.2 中位数在「三峰全错」时无解（inpaint 型素材
    三外观峰全被相似区骗走），信号 4 的平滑峰此时独立胜出（arbitrated=
    "smooth"）；经典缺口维持三峰中位数。方法论详见
    [[滑块验证码 inpaint 缺口检测最佳实践]]（vault Note/AI/经验/）。
    """

    ALPHA_THRESHOLD = 200
    # 三峰分歧阈值（bg px）：低于此值视为共识，走逐像素求和；高于则仲裁。
    # 线上锚定样本分歧 41/141px，合成共识 0~1px，取 12 居中。
    PEAK_DISAGREEMENT_TOL = 12
    # 平滑仲裁置信门（hf 积分中位/最低比值，0.16.5 引入 0.16.6 提为常量）：
    # 真 inpaint 缺口 clock 7.7 / pantry 4.3 / 烛台 3.3 / necklace 1.75；
    # 合成经典压痕夹具（无 inpaint 区）恒 1.03。1.3 = 分离带（1.03→1.75）
    # 中点偏下，两端留白。
    SMOOTH_CONF_MIN = 1.3

    @staticmethod
    def find_gap_contour_contrast(
        bg_bgra: "np.ndarray",
        piece_bgra: "np.ndarray",
    ) -> Tuple[Optional[int], float, Dict]:
        """从 BGRA 数组定位缺口。

        Returns:
            (gap_x, confidence, debug) — gap_x 为压痕左缘在背景图上的像素 x；
            confidence ∈ [0,1]（三峰融合峰-中位差；arbitrated="smooth" 时为
            hf 谷深度 (med-min)/med）；debug 含 bx0 / 四信号 top5 /
            smooth_conf / peak_spread / arbitrated。
            失败返回 (None, confidence, debug)。
        """
        debug: Dict = {}
        try:
            if bg_bgra is None or piece_bgra is None or bg_bgra.ndim < 2 or piece_bgra.ndim < 3:
                return None, 0.0, debug
            h, w = bg_bgra.shape[:2]
            pw, ph = int(piece_bgra.shape[1]), int(piece_bgra.shape[0])
            if pw <= 0 or ph <= 0 or pw >= w:
                return None, 0.0, debug
            bg_bgr = bg_bgra[:, :, :3]
            bg_gray = cv2.cvtColor(bg_bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
            alpha = piece_bgra[:, :, 3]
            mask = (alpha > AliyunJigsawMatcher.ALPHA_THRESHOLD).astype(np.uint8)
            if int(mask.sum()) < 30:
                return None, 0.0, debug
            # 全不透明守卫：截图兜底（omit_background 未开）会产出 alpha 全 255
            # 的拼图条，mask 退化为整条矩形——三信号会在背景纹理上给出"高置信"
            # 的错误峰而非检测失败（0.6.44 review P2）。alpha 无形状信息时直接
            # 判失败，交由 provider 回落经典模板匹配。
            if float(mask.mean()) > 0.9:
                debug["reason"] = "opaque_piece"
                logger.warning(
                    "AliyunJigsawMatcher: piece alpha 全不透明（截图兜底？），"
                    "无形状信息，拒绝轮廓检测"
                )
                return None, 0.0, debug
            # 形状最小 x（拼图条内形状起点，实测恒为 2）
            cols = np.where(mask.any(axis=0))[0]
            bx0 = int(cols[0])

            # 信号 1：Sobel 幅值 × 轮廓
            grad_x = cv2.Sobel(bg_gray, cv2.CV_32F, 1, 0, ksize=3)
            grad_y = cv2.Sobel(bg_gray, cv2.CV_32F, 0, 1, ksize=3)
            mag = cv2.magnitude(grad_x, grad_y)

            # 轮廓 = mask − 腐蚀(mask)；内填 = 腐蚀；外环 = 膨胀(mask) − mask
            eroded = cv2.erode(mask, np.ones((3, 3), np.uint8))
            ring = cv2.dilate(mask, np.ones((5, 5), np.uint8)) - mask
            contour = mask - eroded
            cy, cx = np.nonzero(contour)
            fy, fx = np.nonzero(eroded)
            ry, rx = np.nonzero(ring)
            gy, gx = np.nonzero(mask)  # 全形状点集（信号 4 用）
            if len(cx) < 20:
                return None, 0.0, debug

            max_dx = w - pw
            dxs = np.arange(max_dx + 1, dtype=np.int64)

            def _shifted_mean(ys: np.ndarray, xs_pts: np.ndarray, plane: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
                """点集沿 x 平移 dx 后在 plane 上取均值：(max_dx+1,) 均值与有效计数。

                向量化替代逐 dx 循环（0.6.45：245 次 × 多次花式索引 → 一次 2D
                gather）；y 越界的点（拼图条高于背景的异常素材）一次性剔除，
                原实现对这种情况会直接 IndexError。
                """
                keep = (ys >= 0) & (ys < h)
                ys_k, xs_k = ys[keep], xs_pts[keep]
                shifted = xs_k[:, None] + dxs[None, :]
                valid = (shifted >= 0) & (shifted < w)
                np.clip(shifted, 0, w - 1, out=shifted)
                acc = np.where(valid, plane[ys_k[:, None], shifted], 0.0)
                counts = valid.sum(axis=0)
                means = acc.sum(axis=0) / np.maximum(counts, 1)
                means[counts == 0] = 0.0
                return means.astype(np.float32), counts

            edge, _ = _shifted_mean(cy, cx, mag)
            fill_mean, fill_counts = _shifted_mean(fy, fx, bg_gray)
            ring_mean, ring_counts = _shifted_mean(ry, rx, bg_gray)
            contrast = np.where(
                (fill_counts > 0) & (ring_counts > 0), fill_mean - ring_mean, 0.0
            ).astype(np.float32)

            # 信号 4（0.16.5）：inpaint 平滑度。新一代 aigc 缺口生成是
            # 「把物品从背景抹除」（inpaint），缺口处局部高频显著低于四周
            # （clock 实证 hf(212)=1.54 vs hf(75)=14.10；necklace hf(92)=2.64
            # 全场最低）。alpha 形状沿 x 平移对高频能量积分，**极小值**才是
            # 真缺口——方向与前三信号（峰=max）相反，直接取 raw 曲线 argmin。
            blur = cv2.GaussianBlur(bg_gray, (0, 0), 2.0)
            hf = np.abs(bg_gray - blur)
            smoothness_raw, _ = _shifted_mean(gy, gx, hf)

            # 0.16.10：颜色残留型缺口（B 族）——与 0.16.5 的「纹理抹平型」
            # （A 族）**物理机制不同**，需要分开检测。
            #
            # A 族（clock / necklace / pantry：独立物品 inpaint）：缺口处
            # 高频塌陷 → hf argmin 正确。
            # B 族（2026-12-02 实弹：藤编水果篮，梨被抹掉）：缺口处高频不但
            # 不塌陷（hf(49..58)≈12 vs 中位 13.4，仅 -10%），还把**梨本身的
            # 颜色残留下来**（橄榄绿/芥末黄斑块）。此时 hf argmin 落到右下
            # 画布留白 x=281（hf=0.4）→ 拖到 281 → F015。
            #
            # B 族判据：拼图块自身颜色在背景上的**马氏距离响应**。把 piece
            # 不透明像素的 (B,G,R) 建模为 N(μ,Σ)，背景像素 pearness =
            # exp(-0.5·d²)，取掩码内均值随 dx 的曲线。残留斑块与梨同色 → 峰
            # 极尖；A 族缺口是背景色（非物品色）→ 峰钝。实测峰值/中位：
            #   live(B) 68.8 | clock 2.4 | necklace 1.3 | pantry 4.3
            #   e2e 1.5 | chal 4.1 | cap0161 1.7   → 阈值 10 可完全分开。
            # B 峰随 dx 变化剧烈（±2px 内 68.8→<5），故取 ±2 邻域均值平滑后
            # 找峰，落在残留斑块中心 x≈49（真值 51，残差 2px < 缺口半宽）。
            # A 族回退口径（保留 0.16.5 语义）：hf 谷 argmin。仅在 B 族不命中
            # 时参与仲裁。旧 0.16.9 的 inner_std 绝对阈值已废弃——空白留白
            # hf→0 严格低于任何真缺口，绝对阈值永远会选中留白。
            _smooth_peak = int(smoothness_raw.argmin())
            _smooth_valid = True
            _family = "A"
            # B 族：马氏距离颜色响应。peak/median ≥10 才认定颜色残留型缺口；
            # 阈下（A 族素材实测 ≤4.3）静默回退 hf 谷通路。
            _colour_raw = None
            _colour_ratio = 0.0
            _colour_peak = None
            _op = piece_bgra[:, :, :3][mask.astype(bool)]
            if len(_op) >= 30:
                try:
                    _mu = _op.astype(np.float64).mean(axis=0)
                    _cov = np.cov(_op.astype(np.float64).T) + np.eye(3) * 8.0
                    _diff = bg_bgr.astype(np.float64).reshape(-1, 3) - _mu
                    _m2 = np.einsum("ij,jk,ik->i", _diff, np.linalg.inv(_cov), _diff)
                    _colour_raw = _shifted_mean(gy, gx, np.exp(-0.5 * _m2).reshape(h, w))[0]
                    _bs = np.convolve(_colour_raw, np.ones(5) / 5.0, mode="same")
                    _bmed = float(np.median(_colour_raw))
                    if _bmed > 1e-9:
                        _colour_ratio = float(_bs.max()) / _bmed
                        _colour_peak = int(_bs.argmax())
                        if _colour_ratio >= 10.0:
                            _family = "B"
                            # B 命中时 hf 谷（可能落在留白）不可作为仲裁依据
                            _smooth_valid = False
                except Exception:
                    _family = "A"  # 数值失败静默回退（绝不阻塞求解）

            # 信号 3：内容一致（掩码 SQDIFF，取逆 → 相似度）。保持全分辨率：
            # 实测半分辨率（INTER_AREA）会混合形状边界，模板与压痕失配，
            # 内容信号反投错误峰（imprint_220 偏 43px）——检测正确性优先，
            # 该信号的 7.4ms 开销不省（0.6.45 尝试后回退）。
            content = np.zeros(max_dx + 1, np.float32)
            if ph == h and int(mask.sum()) >= 30:
                mask3 = cv2.cvtColor(mask, cv2.COLOR_GRAY2BGR).astype(np.float32) / 255.0
                piece_bgr = piece_bgra[:, :, :3].astype(np.float32)
                try:
                    sq = cv2.matchTemplate(bg_bgr.astype(np.float32), piece_bgr,
                                           cv2.TM_SQDIFF, mask=mask3).ravel()
                    if np.isfinite(sq).all() and float(sq.max()) > 0:
                        content[: len(sq)] = (float(sq.max()) - sq) / float(sq.max())
                except Exception:
                    pass  # OpenCV 版本不带 mask 参数时静默退化为双信号

            def _norm(v: np.ndarray) -> np.ndarray:
                lo, hi = float(v.min()), float(v.max())
                return (v - lo) / (hi - lo) if hi > lo else np.zeros_like(v)

            # 内容信号区分度门控：真实生成是"压痕叠白"而非纹理拷贝，信号可能
            # 全程平坦——平坦信号 min-max 归一后是纯噪声，会污染融合。只有
            # 存在真实凹点（峰显著高于中位）时才纳入。
            content_gate = float(content.max()) - float(np.median(content)) > 0.15
            combined = _norm(edge) + _norm(np.clip(contrast, 0, None))
            if content_gate:
                combined = combined + _norm(content)
            debug["content_gated"] = not content_gate
            best = int(combined.argmax())
            hi = float(combined.max())
            med = float(np.median(combined))
            confidence = (hi - med) / (hi + 1e-6)

            # 0.16.2 三峰仲裁 / 0.16.5 四峰 + inpaint 平滑仲裁：通道峰位严重
            # 分歧 = 至少一侧被照片纹理污染。0.16.2 用三峰中位数（对经典
            # "压痕叠白"缺口成立：单侧噪声出局）。0.16.5 aigc「独立物品」
            # 素材实证：三信号**全部**被外观相似区骗走（clock 三峰 174/182/75
            # 真值 212；necklace 166/125/138 真值 92）——外观相似性通道对
            # inpaint 缺口系统性失灵，唯一指向真值的是信号 4（inpaint 处
            # 局部高频塌陷，非外观匹配、不会被物品纹理骗）。仲裁升级：
            # 平滑峰与其它三峰都不相邻（> tol）→ 平滑峰胜（aigc 缺口）；
            # 否则维持三峰中位数（经典缺口，平滑信号在纹理图上不可靠）。
            edge_peak = int(edge.argmax())
            contrast_peak = int(np.clip(contrast, 0, None).argmax())
            content_peak = int(content.argmax())
            smooth_peak = _smooth_peak
            # 平滑信号置信度量：真 inpaint 缺口的 hf 是全场显著低点（中位/最低
            # 比值大），平纹理上随机低点则 min≈median（比值≈1）。无条件计算——
            # debug 字典恒引用，仲裁分支与诊断都需要它。
            sm_min = float(smoothness_raw.min())
            sm_med = float(np.median(smoothness_raw))
            smooth_conf = sm_med / sm_min if sm_min > 1e-6 else 1.0
            peaks = [edge_peak, contrast_peak, content_peak]
            spread = max(peaks) - min(peaks)
            arbitrated = False
            # B 族优先：颜色残留峰本身就是缺口的直接证据（A 族素材比值
            # ≤4.3，跨族完全没有重叠），无需再与外观三峰投票。
            if _family == "B" and _colour_peak is not None:
                best = _colour_peak
                arbitrated = "family_b"
                # 比值 → 置信度：实测 live 68.8（→1.0），阈值 10（→0.5），
                # 恒过下方 0.2 门，与 smooth 通路的置信语义同级。
                confidence = min(1.0, _colour_ratio / 20.0)
            elif spread > AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL:
                arbitrated = True
                near_smooth = any(
                    abs(p - smooth_peak) <= AliyunJigsawMatcher.PEAK_DISAGREEMENT_TOL
                    for p in peaks
                )
                # 平滑信号置信门：真 inpaint 缺口是局部高频塌陷——中位/最低
                # 比值 clock 7.7 / pantry 4.3 / necklace 1.75；合成平纹理图
                # （经典压痕夹具）无任何 inpaint，比值恒 1.03（噪声波动）。
                if (not near_smooth and smooth_conf >= AliyunJigsawMatcher.SMOOTH_CONF_MIN
                        and _smooth_valid):
                    best = smooth_peak
                    arbitrated = "smooth"
                    # confidence 语义随仲裁切换（0.16.6 review P2-1/P2-3）：
                    # 三外观融合曲线在 inpaint 素材上本就扁平（clock 实弹旧
                    # conf 仅 0.39），旧值既误导「低 conf=匹配歧义」判读，
                    # 又可能被 <0.2 门否决 smooth 的决定性答案（有解报无解）。
                    # 改用 hf 谷深度 (med-min)/med：clock≈0.87 / necklace≈0.43
                    # / 合成平纹理≈0；门阈值 ≥SMOOTH_CONF_MIN ⇒ conf≥0.23，
                    # 恒过下方 0.2 门，两道门语义自洽。
                    if sm_med > 1e-6:
                        confidence = min(1.0, (sm_med - sm_min) / sm_med)
                else:
                    best = int(np.median(peaks))
                    arbitrated = True

            debug = {
                "bx0": bx0,
                "best_dx": best,
                "edge_top5": [(int(i), round(float(edge[i]), 1)) for i in np.argsort(edge)[::-1][:5]],
                "contrast_top5": [(int(i), round(float(contrast[i]), 1)) for i in np.argsort(contrast)[::-1][:5]],
                "content_top5": [(int(i), round(float(content[i]), 3)) for i in np.argsort(content)[::-1][:5]],
                "smooth_top5": [(int(i), round(float(smoothness_raw[i]), 1)) for i in np.argsort(smoothness_raw)[:5]],
                "smooth_conf": round(smooth_conf, 2),
                "smooth_peak_valid": bool(_smooth_valid),
                "gap_family": _family,
                "colour_ratio": round(_colour_ratio, 2),
                "colour_peak": _colour_peak,
                "combined_best": round(hi, 3),
                "peak_spread": spread,
                "arbitrated": arbitrated,
            }
            if confidence < 0.2:
                logger.warning(f"AliyunJigsawMatcher 置信度过低: {confidence:.2f}（峰不够孤立）")
                return None, float(confidence), debug
            return int(best + bx0), float(min(1.0, confidence)), debug
        except Exception as e:
            logger.error(f"AliyunJigsawMatcher 失败: {e}")
            return None, 0.0, debug

    @staticmethod
    def find_gap_from_bytes(
        bg_bytes: bytes,
        piece_bytes: bytes,
    ) -> Tuple[Optional[int], float, Dict]:
        """bytes 版入口（拼图块必须带 alpha——data:URL 原图即满足）。"""
        try:
            bg = cv2.imdecode(np.frombuffer(bg_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
            piece = cv2.imdecode(np.frombuffer(piece_bytes, np.uint8), cv2.IMREAD_UNCHANGED)
            if bg is None or piece is None:
                return None, 0.0, {}
            if bg.ndim == 2:
                bg = cv2.cvtColor(bg, cv2.COLOR_GRAY2BGRA)
            elif bg.shape[2] == 3:
                bg = cv2.cvtColor(bg, cv2.COLOR_BGR2BGRA)
            if piece.ndim == 2:
                return None, 0.0, {}
            elif piece.shape[2] == 3:
                piece = cv2.cvtColor(piece, cv2.COLOR_BGR2BGRA)  # 无 alpha → 全不透明
            return AliyunJigsawMatcher.find_gap_contour_contrast(bg, piece)
        except Exception as e:
            logger.error(f"AliyunJigsawMatcher.find_gap_from_bytes 失败: {e}")
            return None, 0.0, {}


__all__ = ['SliderImageMatcher', 'AliyunJigsawMatcher',
           'find_gap', 'find_gap_from_bytes', 'find_gap_with_confidence']
