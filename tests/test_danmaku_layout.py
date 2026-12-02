"""弾幕（ASS 字幕）の配置テスト

- 流れるコメント（naka）が同じレーンで追い越して重ならないこと
- 全レーンが埋まったときに 1 レーンへ集中せず、早く空くレーンへ分散すること
- フォント（Meiryo / Bold / 黒縁取り / 影）と行間が公式寄りになっていること
"""

import os
import re
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import nico_api


PLAY_W = nico_api.ASS_PLAY_W
FLOW_MS = nico_api.FLOW_MS


def _comment(body, vpos, pos="naka", size="medium", color="#FFFFFF"):
    return {"body": body, "vposMs": vpos, "pos": pos, "size": size, "color": color}


def _parse_flow(path):
    """生成した ASS から、流れるコメント（\\move 付き）だけ取り出す。"""
    items = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            if not line.startswith("Dialogue: 0,"):
                continue
            m = re.search(r"\\move\((-?\d+),(-?\d+),(-?\d+),(-?\d+)\)", line)
            if not m:
                continue
            head = line.split(",", 3)
            start = _ass_time_to_ms(head[1])
            end = _ass_time_to_ms(head[2])
            x1, y1, x2, y2 = (int(v) for v in m.groups())
            items.append({
                "start": start,
                "end": end,
                "x1": x1,
                "x2": x2,
                "y": y1,
                # x1 = play_w + tw/2 + 20 から文字幅を逆算する
                "tw": 2 * (x1 - PLAY_W - 20),
                "text": line.rstrip("\n").split(",,", 1)[-1],
            })
    return items


def _parse_fixed(path, layer):
    """上/下コメントの (y, 開始ms) を返す。"""
    out = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            if not line.startswith(f"Dialogue: {layer},"):
                continue
            m = re.search(r"\\pos\((-?\d+),(-?\d+)\)", line)
            head = line.split(",")
            if m:
                out.append((int(m.group(2)), _ass_time_to_ms(head[1])))
    return out


def _ass_time_to_ms(text):
    h, m, rest = text.strip().split(":")
    s, cs = rest.split(".")
    return ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(cs) * 10


def _edges_at(item, t):
    """その時刻の (左端, 右端) を px で返す。"""
    span = item["end"] - item["start"]
    ratio = 0.0 if span <= 0 else (t - item["start"]) / span
    cx = item["x1"] + (item["x2"] - item["x1"]) * ratio
    return cx - item["tw"] / 2, cx + item["tw"] / 2


def _min_gap(a, b):
    """2 つの流れるコメントの水平の最小間隔（負なら重なり）。

    どちらかが画面外（左に抜けた）区間は重なりとみなさない。
    """
    if a["y"] != b["y"]:
        return float("inf")
    lo = max(a["start"], b["start"])
    hi = min(a["end"], b["end"])
    if lo > hi:
        return float("inf")
    steps = max(1, int((hi - lo) // 5))
    best = float("inf")
    for i in range(steps + 1):
        t = lo + (hi - lo) * i / steps
        la, ra = _edges_at(a, t)
        lb, rb = _edges_at(b, t)
        if ra < 0 and rb < 0:     # どちらも左に消えている
            continue
        # 重なっていなければ正の間隔、重なっていれば負の値
        best = min(best, max(lb - ra, la - rb))
    return best


class FlowDanmakuTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "danmaku.ass")

    def build(self, comments, font_scale=1.0):
        nico_api.build_ass_file(comments, self.path, font_scale=font_scale)
        return _parse_flow(self.path)

    def test_short_then_long_does_not_overlap(self):
        """短いコメントの直後に長いコメントが来ても重ならない（追い越し防止）"""
        short = _comment("wwwww", 0)
        long_body = "長いコメントは速く流れるので同じレーンだと追い越してしまう" * 3
        longc = _comment(long_body, 300)
        items = self.build([short, longc])
        self.assertEqual(len(items), 2)
        mates = [i for i in items if i["start"] == 300][0]
        first = [i for i in items if i["start"] == 0][0]
        # 追い越すので、同じレーンではなく別レーンへ逃がす
        self.assertNotEqual(first["y"], mates["y"])
        self.assertGreater(_min_gap(first, mates), 0)

    def test_ready_time_waits_for_long_chaser(self):
        """レーンが空いていても、長いコメントは追い越さない時刻まで待つ"""
        tw_short = 200
        tw_long = 3000
        ready = nico_api.flow_ready_time(0, tw_short, tw_long)
        v_new = (PLAY_W + tw_long + 40) / FLOW_MS
        # 待たずに 300ms で出したら追い越す（前提の確認）
        naive = 300
        self.assertGreater(ready, naive)
        # 前のコメントが左へ消える時刻に、新しい左端が前の右端より右にあること
        t_exit = FLOW_MS
        left_new = PLAY_W + 20 - v_new * (t_exit - ready)
        self.assertGreater(left_new, -20)
        # 短いコメント同士ならすぐ流せる（間隔を空けすぎない）
        self.assertLess(nico_api.flow_ready_time(0, tw_short, tw_short), 1000)

    def test_ready_time_is_tight(self):
        """計算した時刻ちょうどなら重ならず、少しでも早いと重なる（詰めすぎ・緩めすぎの両方を見る）"""
        tw_prev, tw_new = 200, 3000
        ready = nico_api.flow_ready_time(0, tw_prev, tw_new)
        v_new = (PLAY_W + tw_new + 40) / FLOW_MS

        def left_edge_at_exit(start):
            return PLAY_W + 20 - v_new * (FLOW_MS - start)

        self.assertGreater(left_edge_at_exit(ready), -20)
        self.assertLess(left_edge_at_exit(ready - 400), -20)

    def test_same_lane_is_reused_after_it_frees(self):
        """十分に時間が空けば上のレーンを使い回す（レーンを無駄に増やさない）"""
        items = self.build([
            _comment("ああああ", 0),
            _comment("ああああ", 3000),
            _comment("ああああ", 6000),
        ])
        self.assertEqual({i["y"] for i in items}, {items[0]["y"]})

    def test_all_lanes_do_not_overlap(self):
        """コメントを大量に流しても、同レーン内で重ならない"""
        comments = [
            _comment("コメント%d" % i, i * 120)
            for i in range(60)
        ]
        items = self.build(comments)
        self.assertGreater(len(items), 0)
        by_lane = {}
        for it in items:
            by_lane.setdefault(it["y"], []).append(it)
        for lane_items in by_lane.values():
            lane_items.sort(key=lambda it: it["start"])
            for a, b in zip(lane_items, lane_items[1:]):
                self.assertGreater(_min_gap(a, b), 0, (a["text"][:20], b["text"][:20]))

    def test_full_lanes_spread_to_earliest_free(self):
        """全レーン満席時は 0 番に集中せず、最も早く空くレーンへ割り当てる"""
        lanes = [None] * 3
        lanes[0] = (0, 3000)    # とても長いコメントが入っていて最も遅く空く
        lanes[1] = (0, 100)
        lanes[2] = (0, 5000)
        chosen = nico_api.choose_flow_lane(lanes, 0, 100)
        self.assertEqual(chosen, 1)

    def test_full_lanes_integration_spreads(self):
        """build_ass_file でも満席時に 0 番レーンへ集中しない"""
        long_body = "とても長いコメント" * 10
        comments = [_comment(long_body, 0)]                 # 0 番レーンを塞ぐ
        comments += [_comment("う", 0) for _ in range(11)]   # 残りを埋める
        comments.append(_comment("ラスト", 0))               # 満席で追加
        items = self.build(comments)
        lanes = sorted({i["y"] for i in items})
        self.assertLessEqual(len(lanes), 12)
        last = [i for i in items if "ラスト" in i["text"]][0]
        first = [i for i in items if long_body[:4] in i["text"]][0]
        self.assertNotEqual(last["y"], first["y"])
        self.assertEqual(last["y"], lanes[1])


class FixedDanmakuTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "fixed.ass")

    def test_pick_lane_prefers_free_lane_then_earliest(self):
        self.assertEqual(nico_api.pick_lane([700, 500, 900], 600), 1)
        self.assertEqual(nico_api.pick_lane([0, 0, 0], 10), 0)
        # 全部埋まっている → 最も早く空くレーン（0 番固定にしない）
        self.assertEqual(nico_api.pick_lane([900, 300, 500], 0), 1)

    def test_ue_spreads_when_full(self):
        comments = [_comment("上コメント", 0, pos="ue") for _ in range(10)]
        nico_api.build_ass_file(comments, self.path)
        ys = [y for y, _ in _parse_fixed(self.path, 1)]
        self.assertGreater(len(set(ys)), 1)

    def test_shita_spreads_when_full(self):
        comments = [_comment("下コメント", 0, pos="shita") for _ in range(10)]
        nico_api.build_ass_file(comments, self.path)
        ys = [y for y, _ in _parse_fixed(self.path, 1)]
        self.assertGreater(len(set(ys)), 1)


class StyleTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "style.ass")

    def style_fields(self, font_scale=1.0):
        nico_api.build_ass_file([_comment("テスト", 0)], self.path, font_scale=font_scale)
        with open(self.path, "r", encoding="utf-8-sig") as f:
            text = f.read()
        line = [l for l in text.splitlines() if l.startswith("Style:")][0]
        fmt = [l for l in text.splitlines() if l.startswith("Format: Name")][0]
        keys = [k.strip() for k in fmt.split(":", 1)[1].split(",")]
        return dict(zip(keys, [v for v in line.split(":", 1)[1].split(",")]))

    def test_font_and_outline(self):
        s = self.style_fields()
        # 公式寄り: スッキリしたゴシック・太字オフ・ちょい透けた白文字・細い黒縁
        self.assertEqual(s["Fontname"], "Yu Gothic UI")
        self.assertEqual(s["Bold"], "0")
        self.assertGreaterEqual(float(s["Outline"]), 1.0)
        self.assertLessEqual(float(s["Outline"]), 1.5)
        self.assertGreaterEqual(float(s["Shadow"]), 0.4)
        self.assertLessEqual(float(s["Shadow"]), 0.8)
        # 白文字（ちょい透け・約90%不透明）・半透明の黒縁
        self.assertEqual(s["PrimaryColour"], "&H1AFFFFFF")
        self.assertEqual(s["OutlineColour"], "&H30000000")

    def test_style_scales_with_font_scale(self):
        small = self.style_fields(0.6)
        big = self.style_fields(1.5)
        self.assertGreater(float(big["Outline"]), float(small["Outline"]))
        self.assertGreater(float(big["Shadow"]), float(small["Shadow"]))

    def test_lane_count_and_spacing(self):
        """弾幕は 12 行までで、行間は文字サイズより広い（窮屈にしない）"""
        comments = [_comment("コメント", i * 50) for i in range(40)]
        nico_api.build_ass_file(comments, self.path)
        items = _parse_flow(self.path)
        nico_api.build_ass_file([_comment("あ", 0)], self.path)
        s = self.style_fields()
        ys = sorted({i["y"] for i in items})
        self.assertLessEqual(len(ys), 12)
        gaps = [b - a for a, b in zip(ys, ys[1:])]
        self.assertTrue(all(g >= float(s["Fontsize"]) for g in gaps), gaps)


class BlackCommentOutlineTest(unittest.TestCase):
    """黒文字だけ白縁（\\3c&HFFFFFF&）にする（黒縁だと文字が潰れるため）"""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "black.ass")

    def _dialogue(self, comments):
        nico_api.build_ass_file(comments, self.path)
        with open(self.path, "r", encoding="utf-8-sig") as f:
            return [l for l in f.read().splitlines() if l.startswith("Dialogue:")]

    def test_black_comment_gets_white_outline(self):
        """黒文字は白縁 + 黒文字タグ（\\c&H000000&）になる"""
        lines = self._dialogue([_comment("黒コメント", 0, color="#000000")])
        self.assertEqual(len(lines), 1)
        self.assertIn("\\3c&HFFFFFF&", lines[0])
        self.assertIn("\\c&H000000&", lines[0])

    def test_other_colors_keep_style_outline(self):
        """白や色付きコメントに白縁タグを付けない（背景で見えなくなる）"""
        for color in ("#FFFFFF", "#FF0000", "#0000FF", "#CCCC99"):
            lines = self._dialogue([_comment("色コメント", 0, color=color)])
            self.assertNotIn("\\3c", lines[0], color)

    def test_fixed_comments_also_get_white_outline(self):
        """上固定・下固定の黒文字にも白縁を付ける"""
        for pos in ("ue", "shita"):
            lines = self._dialogue([_comment("固定", 0, pos=pos, color="#000000")])
            self.assertTrue(lines[0].startswith("Dialogue: 1,"), pos)
            self.assertIn("\\3c&HFFFFFF&", lines[0], pos)

    def test_is_black_comment_color(self):
        for color in ("#000000", "#0A0A0A", "#050505", "#1a1a1a"):
            self.assertTrue(nico_api.is_black_comment_color(color), color)
        # 青は輝度が低いだけで黒ではない / 濃い灰色も黒とはみなさない
        for color in ("#FFFFFF", "#0000FF", "#333333", "", "#FFF"):
            self.assertFalse(nico_api.is_black_comment_color(color), color)


if __name__ == "__main__":
    unittest.main()
