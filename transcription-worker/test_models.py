"""models.unload_models / release_gpu_cache GPU-reclamation behavior."""

from unittest.mock import MagicMock


def test_unload_models_clears_dict_and_calls_gc_and_cuda(monkeypatch):
    fake_gc = MagicMock()
    fake_torch = MagicMock()
    fake_torch.cuda.is_available.return_value = True
    monkeypatch.setitem(__import__("sys").modules, "gc", fake_gc)
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    from models import unload_models

    models = {"asr": object(), "diarize": object()}
    unload_models(models)

    assert models == {}
    fake_gc.collect.assert_called_once_with()
    fake_torch.cuda.synchronize.assert_called_once_with()
    fake_torch.cuda.empty_cache.assert_called_once_with()


def test_unload_models_no_cuda_is_safe(monkeypatch):
    fake_torch = MagicMock()
    fake_torch.cuda.is_available.return_value = False
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    from models import unload_models

    models = {"asr": object()}
    unload_models(models)
    assert models == {}
    fake_torch.cuda.synchronize.assert_not_called()


def test_unload_models_idempotent(monkeypatch):
    fake_torch = MagicMock()
    fake_torch.cuda.is_available.return_value = False
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    from models import unload_models

    models = {"asr": object()}
    unload_models(models)
    unload_models(models)
    assert models == {}


def test_release_gpu_cache_returns_blocks_to_driver(monkeypatch):
    fake_torch = MagicMock()
    fake_torch.cuda.is_available.return_value = True
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    from models import release_gpu_cache

    release_gpu_cache()

    fake_torch.cuda.synchronize.assert_called_once_with()
    fake_torch.cuda.empty_cache.assert_called_once_with()


def test_release_gpu_cache_noop_without_cuda(monkeypatch):
    fake_torch = MagicMock()
    fake_torch.cuda.is_available.return_value = False
    monkeypatch.setitem(__import__("sys").modules, "torch", fake_torch)

    from models import release_gpu_cache

    release_gpu_cache()

    fake_torch.cuda.synchronize.assert_not_called()
    fake_torch.cuda.empty_cache.assert_not_called()


def test_load_parakeet_uses_nemo_from_pretrained(monkeypatch):
    """Lazy-import contract: the NeMo import happens inside the loader and
    receives the configured model name."""
    calls = {}

    class FakeNemoAsr:
        class models:
            class ASRModel:
                @staticmethod
                def from_pretrained(model_name):
                    calls["model"] = model_name
                    return "asr-model"

    import sys
    import types

    monkeypatch.setitem(sys.modules, "nemo", types.ModuleType("nemo"))
    fake_asr_pkg = types.ModuleType("nemo.collections.asr")
    fake_asr_pkg.models = FakeNemoAsr.models
    monkeypatch.setitem(
        sys.modules, "nemo.collections", types.ModuleType("nemo.collections")
    )
    monkeypatch.setitem(sys.modules, "nemo.collections.asr", fake_asr_pkg)

    from models import load_parakeet

    assert load_parakeet("nvidia/parakeet-tdt-0.6b-v3", "/cache") == "asr-model"
    assert calls["model"] == "nvidia/parakeet-tdt-0.6b-v3"


def test_load_diarization_uses_sortformer_from_pretrained(monkeypatch):
    calls = {}

    class FakeSortformerEncLabelModel:
        @staticmethod
        def from_pretrained(model_name):
            calls["model"] = model_name
            return "diarize-model"

    import sys
    import types

    fake_diar = types.ModuleType("nemo.collections.asr.models.sortformer_diar_models")
    fake_diar.SortformerEncLabelModel = FakeSortformerEncLabelModel
    fake_models_pkg = types.ModuleType("nemo.collections.asr.models")
    fake_models_pkg.SortformerEncLabelModel = FakeSortformerEncLabelModel
    monkeypatch.setitem(sys.modules, "nemo", types.ModuleType("nemo"))
    monkeypatch.setitem(
        sys.modules, "nemo.collections", types.ModuleType("nemo.collections")
    )
    monkeypatch.setitem(
        sys.modules, "nemo.collections.asr", types.ModuleType("nemo.collections.asr")
    )
    monkeypatch.setitem(sys.modules, "nemo.collections.asr.models", fake_models_pkg)
    monkeypatch.setitem(
        sys.modules, "nemo.collections.asr.models.sortformer_diar_models", fake_diar
    )

    from models import load_diarization

    assert (
        load_diarization("nvidia/Nemotron-3-Diarization", "/cache") == "diarize-model"
    )
    assert calls["model"] == "nvidia/Nemotron-3-Diarization"
