"""Apply the local trial/stop-time fix to the downloaded FairTicket runner."""

import sys
from pathlib import Path


PATCHES = (
    (
        "        target_start = self._resolve_target_start()\n"
        "        self._wait_for_query_start(target_start)\n",
        "        target_start = self._resolve_target_start()\n"
        "        stop_at = self._resolve_stop_at(target_start)\n"
        "        self._wait_for_query_start(target_start)\n",
    ),
    (
        "            if self._should_stop():\n",
        "            if self._should_stop(stop_at):\n",
    ),
    (
        "                len(candidates),\n"
        "            )\n"
        "            if not candidates:\n",
        "                len(candidates),\n"
        "            )\n"
        "            if not self.cfg.auto_submit:\n"
        "                logging.info(\n"
        "                    \"试跑通过：登录与查票正常，查到 %s 条车次，符合条件的票源 %s 个；未提交订单\",\n"
        "                    len(tickets),\n"
        "                    len(candidates),\n"
        "                )\n"
        "                return 0\n"
        "            if not candidates:\n",
    ),
    (
        "    def _resolve_target_start(self) -> Optional[datetime]:\n"
        "        return _resolve_schedule_time(self.cfg.start_at, self.clock.now())\n\n"
        "    def _wait_for_query_start(self, target_start: Optional[datetime]) -> None:\n",
        "    def _resolve_target_start(self) -> Optional[datetime]:\n"
        "        return _resolve_schedule_time(self.cfg.start_at, self.clock.now())\n\n"
        "    def _resolve_stop_at(self, target_start: Optional[datetime]) -> Optional[datetime]:\n"
        "        stop_at = _resolve_schedule_time(self.cfg.stop_at, target_start or self.clock.now())\n"
        "        if stop_at and target_start and len(self.cfg.stop_at) == 8 and stop_at <= target_start:\n"
        "            stop_at += timedelta(days=1)\n"
        "        return stop_at\n\n"
        "    def _wait_for_query_start(self, target_start: Optional[datetime]) -> None:\n",
    ),
    (
        "    def _should_stop(self) -> bool:\n"
        "        now = self.clock.now()\n"
        "        stop_at = _resolve_schedule_time(self.cfg.stop_at, now)\n"
        "        if not stop_at:\n"
        "            return False\n"
        "        if len(self.cfg.stop_at) == 8 and stop_at < now:\n"
        "            stop_at += timedelta(days=1)\n"
        "        return now >= stop_at\n",
        "    def _should_stop(self, stop_at: Optional[datetime]) -> bool:\n"
        "        return stop_at is not None and self.clock.now() >= stop_at\n",
    ),
)


def patch_runner(path: Path) -> bool:
    source = path.read_text(encoding="utf-8")
    updated = source
    changed = False
    for old, new in PATCHES:
        if updated.count(old) == 1:
            updated = updated.replace(old, new, 1)
            changed = True
        elif updated.count(new) != 1:
            raise RuntimeError(f"上游 runner.py 已变化，无法安全应用试跑修补：{old[:70]!r}")
    if changed:
        path.write_text(updated, encoding="utf-8")
    return changed


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/app/12306FairTicket/ticket_app/runner.py")
    print("试跑修补：已应用" if patch_runner(target) else "试跑修补：已存在")
