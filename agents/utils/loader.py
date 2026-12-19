# agents/loader.py

import importlib
import pkgutil


def load_agents(package_name: str = "agents") -> list[str]:
    """Descubre e importa los módulos que registran agentes."""

    importlib.invalidate_caches()

    package = importlib.import_module(package_name)
    loaded_modules = []

    modules = sorted(
        pkgutil.iter_modules(package.__path__),
        key=lambda item: item.name,
    )

    for module in modules:
        # Omite subcarpetas, módulos privados y archivos de infraestructura.
        if (
            module.ispkg
            or module.name.startswith("_")
            or module.name in {"base", "loader"}
        ):
            continue

        full_name = f"{package.__name__}.{module.name}"

        try:
            importlib.import_module(full_name)
        except Exception as exc:
            raise RuntimeError(
                f"No se pudo cargar el módulo '{full_name}'."
            ) from exc

        loaded_modules.append(full_name)

    return loaded_modules