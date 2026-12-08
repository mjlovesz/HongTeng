"""通用工具：哈希、时间、链式日志的密钥。只依赖标准库。"""
import datetime
import hashlib
import hmac
import json
import secrets
from pathlib import Path

_key = None  # None=未读；b''=没有密钥；bytes=密钥
_head_dir = None  # 事件日志末条记录（序号、哈希）存放目录；None=~/.hongteng/heads


def set_head_dir(path) -> None:
    """测试和审计用：把末条记录的存放目录指到别处。传 None 恢复默认。"""
    global _head_dir
    _head_dir = Path(path) if path else None


def state_dir() -> Path:
    """用户目录下的状态目录。老名字 ~/.sixagents 还在的，第一次用时改名过来：旧项目的事件链还能校验。"""
    new = Path.home() / ".hongteng"
    old = Path.home() / ".sixagents"
    if not new.exists() and old.is_dir():
        try:
            old.rename(new)
        except OSError:
            pass  # 迁移失败就照新目录用，不复用旧目录
    return new


def head_file(db_path):
    """一个注册表对应一个末条记录文件，按库文件路径的哈希命名。内存库不记。"""
    if str(db_path) == ":memory:":
        return None
    d = _head_dir or (state_dir() / "heads")
    return d / (sha256_bytes(str(Path(db_path).resolve()).encode("utf-8"))[:32] + ".head")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def canonical(obj) -> str:
    """写进哈希的规范化串：键排序、紧凑。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def dump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def now() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def parse_time(s: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(s)
    if dt.tzinfo is None:
        raise ValueError("时间要带时区，例如 2026-12-04T10:00:00+08:00")
    return dt


def minutes_between(a: str, b: str) -> float:
    return (parse_time(b) - parse_time(a)).total_seconds() / 60


def harness_hash(engine_dir) -> str:
    """工具层指纹：engine 目录下所有顶层 .py 的内容哈希。契约、审计、每次运行都记它。"""
    h = hashlib.sha256()
    for p in sorted(Path(engine_dir).glob("*.py")):
        h.update(p.name.encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()


def median(xs) -> float:
    xs = sorted(float(x) for x in xs)
    n = len(xs)
    if n == 0:
        raise ValueError("空列表没有中位数")
    if n % 2:
        return xs[n // 2]
    return (xs[n // 2 - 1] + xs[n // 2]) / 2


def sqlite_connect(path, schema=()):
    import sqlite3
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    for s in schema:
        db.execute(s)
    db.commit()
    return db


def _read_key() -> bytes:
    """链式日志的密钥，放在用户目录下，不在项目里也不在仓库里。拿不到就用无密钥哈希。"""
    global _key
    if _key is None:
        try:
            d = state_dir()
            d.mkdir(exist_ok=True)
            f = d / "chain.key"
            if not f.exists():
                f.write_bytes(secrets.token_bytes(32))
            _key = f.read_bytes()
        except OSError:
            _key = b""
    return _key


def set_chain_key(key: bytes) -> None:
    """测试用。"""
    global _key
    _key = key


def chain_keyed() -> bool:
    return bool(_read_key())


def chain_mac(prev: str, body: str) -> str:
    key = _read_key()
    if key:
        return hmac.new(key, (prev + body).encode("utf-8"), hashlib.sha256).hexdigest()
    return sha256_bytes((prev + body).encode("utf-8"))
