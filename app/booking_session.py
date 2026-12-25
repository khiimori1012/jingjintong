"""同一账号抢票时，阻止其他进程查询历史订单；支持同账号多路线并发等待，进程退出后自动解除。"""
from contextlib import contextmanager
import fcntl

from . import config


def is_booking_active(user_id: str) -> bool:
    """无阻塞探测当前账号是否有抢票子进程正在运行。"""
    active_path = config.user_data_dir(user_id) / "booking_session.lock"
    if not active_path.exists():
        return False
    with active_path.open("a") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        else:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False


@contextmanager
def booking(user_id: str):
    data_dir = config.user_data_dir(user_id)
    data_dir.mkdir(parents=True, exist_ok=True)
    active_path = data_dir / "booking_session.lock"
    inflight_path = data_dir / "booking_inflight_queries.lock"
    with active_path.open("a") as active_handle:
        # 共享锁标记正在抢票：同账号多条路线可同时等待开售，同时立竿见影拦住新的后台查单。
        fcntl.flock(active_handle.fileno(), fcntl.LOCK_SH)
        try:
            # 等待此前已经开始的订单查询自然结束，随后立即释放，不阻塞同账号另一条抢票路线。
            with inflight_path.open("a") as inflight_handle:
                fcntl.flock(inflight_handle.fileno(), fcntl.LOCK_EX)
                fcntl.flock(inflight_handle.fileno(), fcntl.LOCK_UN)
            yield
        finally:
            fcntl.flock(active_handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def order_queries(user_id: str):
    data_dir = config.user_data_dir(user_id)
    data_dir.mkdir(parents=True, exist_ok=True)
    inflight_path = data_dir / "booking_inflight_queries.lock"
    with inflight_path.open("a") as inflight_handle:
        fcntl.flock(inflight_handle.fileno(), fcntl.LOCK_SH)
        try:
            if is_booking_active(user_id):
                yield False
            else:
                yield True
        finally:
            fcntl.flock(inflight_handle.fileno(), fcntl.LOCK_UN)
