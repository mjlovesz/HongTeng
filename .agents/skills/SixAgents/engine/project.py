"""项目上下文：项目目录、注册表、契约、工具层指纹。所有命令都从它出发。"""
from pathlib import Path

from engine import contract as contract_mod
from engine import registry as reg_mod
from engine import util


class ProjectError(Exception):
    pass


class Project:
    def __init__(self, root, skill_dir=None, tasks_root=None):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ProjectError("项目目录不存在：" + str(self.root))
        self.skill_dir = Path(skill_dir).resolve() if skill_dir else Path(__file__).resolve().parent.parent
        self.engine_dir = self.skill_dir / "engine"
        self.tasks_root = Path(tasks_root).resolve() if tasks_root else self.skill_dir.parents[2] / "tasks"
        self.reg = reg_mod.Registry(self.root / "state.db")
        self.harness = util.harness_hash(self.engine_dir)
        self._contract = None

    def close(self):
        self.reg.close()

    # ---- 契约 ----
    def contract_path(self):
        return self.root / "contract.yaml"

    def load_contract(self):
        """读契约并核对冻结哈希。文件被改过就拒绝继续。"""
        path = self.contract_path()
        if not path.is_file():
            return None
        obj, sha = contract_mod.read(path)
        frozen = self.reg.meta_get("contract_sha256")
        if frozen is not None and sha != frozen:
            raise contract_mod.ContractError([
                "契约文件和批准时的哈希不一致。改目标或范围要出契约的新版本，重新走 approve-contract。"])
        self._contract = obj
        return obj

    @property
    def contract(self):
        if self._contract is None:
            raise ProjectError("契约还没载入，先调 load_contract()")
        return self._contract

    def require_contract(self):
        obj = self.load_contract()
        if obj is None:
            raise ProjectError("项目目录里没有 contract.yaml")
        errors = contract_mod.validate(obj)
        if errors:
            raise contract_mod.ContractError(errors)
        return obj

    # ---- 路径 ----
    def trial_dir(self, trial_id) -> Path:
        return self.root / "trials" / trial_id

    def tasks_dir(self) -> Path:
        return self.root / "tasks"

    def library(self):
        """跨项目的经验库与发布表。"""
        return reg_mod.Registry(self.skill_dir / "experience" / "library.db", reg_mod.LIBRARY_SCHEMA)
