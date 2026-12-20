import importlib
import logging

from telegram.ext import Application

from core.base_module import BaseModule

logger = logging.getLogger("shuangxiang.loader")


class ModuleLoader:
    def __init__(self, config: dict):
        self.config = config
        self.loaded_modules: dict[str, BaseModule] = {}

    def load_module(self, module_path: str, app: Application) -> None:
        if module_path in self.loaded_modules:
            return
        # setup/on_load 是同步装载流程；失败时恢复注册表，避免半装载模块处理消息。
        handlers = {group: list(items) for group, items in getattr(app, "handlers", {}).items()}
        try:
            mod        = importlib.import_module(module_path)
            class_name = "".join(w.capitalize() for w in module_path.split(".")[-1].split("_"))
            cls        = getattr(mod, class_name)
            instance: BaseModule = cls(self.config)
            instance.setup(app)
            instance.on_load()
            self.loaded_modules[module_path] = instance
        except Exception as e:
            if hasattr(app, "handlers"):
                app.handlers.clear()
                app.handlers.update(handlers)
            logger.exception("[加载失败] %s: %s", module_path, e)

    def load_all(self, app: Application) -> None:
        for module_path in self.config.get("modules", []):
            self.load_module(module_path, app)

    def list_modules(self) -> list[str]:
        return list(self.loaded_modules.keys())
