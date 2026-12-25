"""Unit tests for bounded OCR alignment, pure-stdlib PNG decoder, FIFO read slot, and fan-out."""
from __future__ import annotations

import binascii
from pathlib import Path
import struct
import tempfile
import unittest
import zlib

from pfa.adapters.im_gateway.base import MockIMGatewayAdapter
from pfa.adapters.ledger.base import InMemoryLedgerAdapter
from pfa.adapters.llm.base import MockLLMProvider
from pfa.connector.alignment import BoundedWindowAligner, normalize_boundary_whitespace
from pfa.connector.group_worker import BatchScope, GroupFanoutWorker
from pfa.connector.png_pixels import decode_png, rgba_fingerprint
from pfa.connector.read_slot import SharedReadSlot
from pfa.core.security import atomic_json_write


def _make_tiny_png(width: int, height: int, rgba_pixel: bytes) -> bytes:
    """Construct a valid minimal 8-bit RGBA PNG using pure stdlib."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        crc = binascii.crc32(kind + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    raw = b"".join(b"\x00" + rgba_pixel * width for _ in range(height))
    idat = zlib.compress(raw)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


class ConnectorTests(unittest.TestCase):
    def test_ocr_whitespace_protects_numbers_and_tokens(self) -> None:
        self.assertEqual(normalize_boundary_whitespace("预计 11 月 4 日 发出 50 pcs"), "预计11月4日发出50 pcs")
        # Numeric and alphanumeric internal spacing MUST NEVER be merged!
        self.assertNotEqual(normalize_boundary_whitespace("1 0"), "10")
        self.assertNotEqual(normalize_boundary_whitespace("I R"), "IR")
        self.assertNotEqual(normalize_boundary_whitespace("二 十"), "二十")

    def test_bounded_alignment_accepts_benign_layout_and_rejects_fact_changes(self) -> None:
        aligner = BoundedWindowAligner(known_contact_stems=("Alex",))
        prev = [
            {"type": "text", "sender": "Alex 👊", "text": "您好，铝支架50pcs已经上线CNC加工了。"},
            {"type": "text", "sender": "me", "text": "收到，请确认一下预计表面处理和发货日期。"},
            {"type": "text", "sender": "Alex", "text": "好的👌"},
        ]
        curr_benign = [
            {"type": "text", "sender": "Alex", "text": "您好，铝支架 50pcs 已经上线 CNC 加工了。"},
            {"type": "text", "sender": "me", "text": "收到，请确认一下预计表面处理和发货日期。"},
            {"type": "text", "sender": "Alex 👊", "text": "好的"},
            {"type": "text", "sender": "Alex", "text": "明天下午安排顺丰发出。"},
        ]
        aligned = aligner.align(prev, curr_benign)
        self.assertTrue(aligned["aligned"])
        self.assertEqual(aligned["mode"], "bounded_ocr_display")
        self.assertEqual(len(aligned["new_messages"]), 1)
        # Raw text is preserved unmodified
        self.assertEqual(aligned["new_messages"][0]["text"], "明天下午安排顺丰发出。")

        # Mutating quantity 50 -> 5 0 MUST fail closed as window_gap!
        curr_corrupt_num = [
            {"type": "text", "sender": "Alex", "text": "您好，铝支架5 0pcs已经上线CNC加工了。"},
            {"type": "text", "sender": "me", "text": "收到，请确认一下预计表面处理和发货日期。"},
            {"type": "text", "sender": "Alex", "text": "好的"},
        ]
        failed = aligner.align(prev, curr_corrupt_num)
        self.assertFalse(failed["aligned"])
        self.assertEqual(failed["mode"], "window_gap")

        # Only 2 overlapping messages with OCR jitter (below MIN_OVERLAP_MESSAGES=3) MUST fail closed!
        short_fail = aligner.align(prev[:2], curr_benign[:2])
        self.assertFalse(short_fail["aligned"])

    def test_pure_stdlib_png_decoder_and_fingerprint(self) -> None:
        png_a = _make_tiny_png(2, 2, b"\x10\x20\x30\xff")
        png_b = _make_tiny_png(2, 2, b"\x10\x20\x31\xff")
        w, h, pixels = decode_png(png_a)
        self.assertEqual((w, h, len(pixels)), (2, 2, 16))
        fp_a = rgba_fingerprint(png_a)
        fp_b = rgba_fingerprint(png_b)
        self.assertNotEqual(fp_a["rgba_sha256"], fp_b["rgba_sha256"])
        with self.assertRaises(ValueError):
            decode_png(b"not-a-png")

    def test_shared_read_slot_fifo_and_in_flight_retention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = SharedReadSlot(Path(tmp) / "slot")
            rt_a = Path(tmp) / "rt_a"
            rt_b = Path(tmp) / "rt_b"
            rt_a.mkdir(mode=0o700)
            rt_b.mkdir(mode=0o700)

            # Group A starts a job that remains in-flight (polling) -> slot stays reserved!
            def start_a():
                atomic_json_write(rt_a / "reader_state.json", {"phase": "polling", "job_id": "j1"})
                return {"ok": True, "awaiting_body": True}

            res_a = slot.run_with_slot(caller_runtime=rt_a, group="Group-A", callback=start_a, now_epoch=1000.0)
            self.assertTrue(res_a["awaiting_body"])

            # Group B tries to acquire -> must wait in FIFO position 1, never preempting A!
            res_b = slot.run_with_slot(
                caller_runtime=rt_b,
                group="Group-B",
                callback=lambda: {"should_not_run": True},
                now_epoch=1005.0,
            )
            self.assertEqual(res_b["phase"], "waiting_global_read_slot")
            self.assertEqual(res_b["queue_position"], 1)

            # Once Group A finishes durably (complete), Group B acquires the slot cleanly.
            atomic_json_write(rt_a / "reader_state.json", {"phase": "complete", "job_id": "j1"})

            def run_b():
                atomic_json_write(rt_b / "reader_state.json", {"phase": "complete", "job_id": "j2"})
                return {"ok": True, "group": "Group-B"}

            res_b2 = slot.run_with_slot(caller_runtime=rt_b, group="Group-B", callback=run_b, now_epoch=1010.0)
            self.assertTrue(res_b2["ok"])
            self.assertEqual(res_b2["group"], "Group-B")

    def test_group_fanout_single_read_multi_batch_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gw = MockIMGatewayAdapter()
            ledger = InMemoryLedgerAdapter()
            llm = MockLLMProvider()
            group = "Acme & MultiBatch Vendor"
            gw.seed_group(
                group,
                [{"id": "m1", "type": "text", "sender": "Sam", "text": "本周五安排两批一起发出。"}],
            )
            main_ok = ledger.create_record("main", {"Supplier": "Vendor-M", "Part / Model": "M-1", "Batch Quantity": 20})

            worker = GroupFanoutWorker(
                group=group,
                group_runtime_dir=Path(tmp) / "grp",
                gateway=gw,
                ledger=ledger,
                llm=llm,
                batches=[
                    BatchScope("b_good", "REQ-1", main_ok["record_id"], "Vendor-M", "M-1", 20, "2026-11-10", "Sam"),
                    # Missing main record ID -> fails this batch ONLY without blocking b_good!
                    BatchScope("b_missing", "REQ-2", "rec_nonexistent", "Vendor-M", "M-2", 30, "2026-11-12", "Sam"),
                ],
            )
            res = worker.run_once()
            self.assertFalse(res["ok"])
            self.assertEqual(len(gw.jobs), 1)  # Exactly ONE group-level read!
            by_id = {b["batch_id"]: b for b in res["batches"]}
            self.assertTrue(by_id["b_good"]["ok"])
            self.assertFalse(by_id["b_missing"]["ok"])


if __name__ == "__main__":
    unittest.main()
