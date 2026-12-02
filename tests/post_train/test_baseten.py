"""Unit tests for the Baseten provider with HTTP and the Loops SDK mocked."""

import json
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from ax.post_train import baseten
from ax.post_train.baseten import (
    IGNORE_INDEX,
    BasetenClient,
    BasetenError,
    BasetenProvider,
    LoopsProvisioningError,
    cost_note,
    encode_sft_example,
    estimate_sft_cost,
    parse_served_model,
    resolve_api_key,
    resolve_loops_mode,
    run_sft,
)


def _caps(**serverless: bool) -> MagicMock:
    """A /loops/capabilities response with the given serverless flags."""
    return _response(
        200,
        {
            "supported_models": [
                {"model_name": name, "enabled": True, "serverless": flag}
                for name, flag in serverless.items()
            ]
        },
    )


def _response(status: int, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.content = b"{}" if payload is not None else b""
    resp.json.return_value = payload or {}
    resp.text = str(payload)
    return resp


@pytest.fixture
def client() -> tuple[BasetenClient, MagicMock]:
    """A client with a mocked requests session."""
    with patch("ax.post_train.baseten.requests.Session") as session_cls:
        session = session_cls.return_value
        bt = BasetenClient("bt_test")
    return bt, session


class _Tokenizer:
    """Deterministic stand-in for a HF fast tokenizer.

    Renders ``U:<text>|`` and ``A:<text>|`` per turn, with ``A:`` as the
    generation prompt, and tokenizes one character per token with offsets.
    """

    def apply_chat_template(
        self, messages: list, *, tokenize: bool, add_generation_prompt: bool
    ) -> str:
        text = "".join(
            f"{'A' if m['role'] == 'assistant' else 'U'}:{m['content']}|"
            for m in messages
        )
        if add_generation_prompt:
            text += "A:"
        assert not tokenize
        return text

    def __call__(
        self,
        text: str,
        *,
        add_special_tokens: bool,
        return_offsets_mapping: bool = False,
    ) -> dict:
        enc: dict = {"input_ids": [ord(c) % 50 for c in text]}
        if return_offsets_mapping:
            enc["offset_mapping"] = [(i, i + 1) for i in range(len(text))]
        return enc


class _Future:
    def __init__(self, value: object) -> None:
        self.value = value

    def result(self, timeout: float | None = None) -> object:
        return self.value


class _Trainer:
    """Records every Loops call the SFT loop makes."""

    run_id = "run1"

    def __init__(self) -> None:
        self.fb_batches: list[list] = []
        self.fwd_batches: list[list] = []
        self.steps = 0
        self.saved: str | None = None

    def get_tokenizer(self) -> _Tokenizer:
        return _Tokenizer()

    def forward_backward(self, data: list) -> _Future:
        self.fb_batches.append(data)
        return _Future(types.SimpleNamespace(loss=0.5))

    def forward(self, data: list) -> _Future:
        self.fwd_batches.append(data)
        return _Future(types.SimpleNamespace(loss=0.7))

    def optim_step(self, adam: object) -> _Future:
        self.steps += 1
        return _Future(None)

    def save_weights_for_sampler(self, name: str) -> _Future:
        self.saved = name
        return _Future(
            types.SimpleNamespace(
                path=f"bt://loops:{self.run_id}/sampler_weights/{name}"
            )
        )


def _fake_sdk(trainer: _Trainer) -> types.SimpleNamespace:
    service = MagicMock()
    service.create_lora_training_client.return_value = trainer
    return types.SimpleNamespace(
        ServiceClient=MagicMock(return_value=service),
        Datum=lambda **kw: kw,
        ModelInput=types.SimpleNamespace(from_ints=lambda ids: list(ids)),
        TensorData=lambda **kw: kw,
        AdamParams=lambda **kw: kw,
        _service=service,
    )


def _write_sft(path: Path, rows: int) -> None:
    with path.open("w") as fh:
        for i in range(rows):
            fh.write(
                json.dumps(
                    {
                        "messages": [
                            {"role": "user", "content": f"question {i}"},
                            {"role": "assistant", "content": "answer"},
                        ]
                    }
                )
                + "\n"
            )


@pytest.mark.unit
def test_resolve_api_key_prefers_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment variable wins over the profile value."""
    monkeypatch.setenv("BASETEN_API_KEY", "env-key")
    assert resolve_api_key("profile-key") == "env-key"
    monkeypatch.delenv("BASETEN_API_KEY")
    assert resolve_api_key("profile-key") == "profile-key"
    with pytest.raises(BasetenError):
        resolve_api_key(None)


@pytest.mark.unit
def test_encode_masks_prompt_and_shifts_labels() -> None:
    """Prompt positions are ignored and labels are shifted by one."""
    messages = [
        {"role": "user", "content": "ab"},
        {"role": "assistant", "content": "xy"},
    ]
    encoded = encode_sft_example(_Tokenizer(), messages, max_seq_len=100)
    assert encoded is not None
    inputs, targets = encoded
    full = _Tokenizer()("U:ab|A:xy|", add_special_tokens=False)["input_ids"]
    n_prompt = len("U:ab|A:")
    assert inputs == full[:-1]
    assert len(targets) == len(inputs)
    assert targets[: n_prompt - 1] == [IGNORE_INDEX] * (n_prompt - 1)
    assert targets[n_prompt - 1 :] == full[n_prompt:]


@pytest.mark.unit
def test_encode_counts_a_boundary_straddling_token_as_reply() -> None:
    """A token spanning the prompt/reply boundary is trained on, not masked."""

    class _Pairs(_Tokenizer):
        def __call__(
            self,
            text: str,
            *,
            add_special_tokens: bool,
            return_offsets_mapping: bool = False,
        ) -> dict:
            spans = [(i, min(i + 2, len(text))) for i in range(0, len(text), 2)]
            enc: dict = {"input_ids": [ord(text[a]) % 50 for a, _ in spans]}
            if return_offsets_mapping:
                enc["offset_mapping"] = spans
            return enc

    messages = [
        {"role": "user", "content": "abc"},
        {"role": "assistant", "content": "xy"},
    ]
    encoded = encode_sft_example(_Pairs(), messages, max_seq_len=100)
    assert encoded is not None
    _, targets = encoded
    masked = sum(t == IGNORE_INDEX for t in targets)
    assert masked == len("U:abc|A:") // 2 - 1


@pytest.mark.unit
def test_encode_falls_back_without_offsets() -> None:
    """Slow tokenizers without offsets still get a prompt-length mask."""

    class _Slow(_Tokenizer):
        def __call__(
            self,
            text: str,
            *,
            add_special_tokens: bool,
            return_offsets_mapping: bool = False,
        ) -> dict:
            if return_offsets_mapping:
                raise NotImplementedError
            return super().__call__(text, add_special_tokens=add_special_tokens)

    messages = [
        {"role": "user", "content": "ab"},
        {"role": "assistant", "content": "xy"},
    ]
    assert encode_sft_example(_Slow(), messages, 100) == encode_sft_example(
        _Tokenizer(), messages, 100
    )


@pytest.mark.unit
def test_encode_drops_rows_truncated_to_prompt_only() -> None:
    """A row whose reply falls outside max_seq_len has nothing to learn."""
    messages = [
        {"role": "user", "content": "a long prompt"},
        {"role": "assistant", "content": "x"},
    ]
    assert encode_sft_example(_Tokenizer(), messages, max_seq_len=5) is None


@pytest.mark.unit
def test_run_sft_batches_epochs_and_saves(tmp_path: Path) -> None:
    """The loop steps once per batch per epoch, evals, and publishes weights."""
    trainer = _Trainer()
    sdk = _fake_sdk(trainer)
    sft = tmp_path / "sft.jsonl"
    ev = tmp_path / "sft_eval.jsonl"
    _write_sft(sft, 5)
    _write_sft(ev, 2)
    deactivated: list[str] = []
    with patch.object(baseten, "_loops", sdk):
        result = run_sft(
            sdk._service,
            sft_path=sft,
            eval_path=ev,
            base_model="Qwen/Qwen3.5-9B",
            output_model="m1",
            lora_rank=16,
            epochs=2,
            max_seq_len=512,
            on_progress=lambda _: None,
            deactivate=deactivated.append,
            batch_size=2,
        )
    assert deactivated == ["run1"]
    sdk._service.create_lora_training_client.assert_called_once_with(
        base_model="Qwen/Qwen3.5-9B", rank=16, max_seq_len=512
    )
    assert trainer.steps == 6
    assert [len(b) for b in trainer.fb_batches] == [2, 2, 1, 2, 2, 1]
    assert len(trainer.fwd_batches) == 2
    assert trainer.saved == "m1"
    assert result["run_id"] == "run1"
    assert result["checkpoint_path"] == "bt://loops:run1/sampler_weights/m1"
    assert [h["epoch"] for h in result["history"]] == [1, 2]
    assert result["history"][0]["eval_loss"] == pytest.approx(0.7)
    datum = trainer.fb_batches[0][0]
    assert datum["loss_fn_inputs"]["target_tokens"]["dtype"] == "int64"


@pytest.mark.unit
def test_provider_train_deactivates_trainer_even_on_failure(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A failing step still tears the provisioned trainer down."""
    bt, session = client
    trainer = _Trainer()
    trainer.forward_backward = MagicMock(side_effect=RuntimeError("oom"))  # type: ignore[method-assign]
    sdk = _fake_sdk(trainer)
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.return_value = _response(200, {})
    with (
        patch.object(baseten, "_loops", sdk),
        patch.object(baseten, "run_sft", wraps=baseten.run_sft) as run,
        pytest.raises(RuntimeError, match="oom"),
    ):
        BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    run.assert_called_once()
    assert session.request.call_args.args[:2] == (
        "POST",
        "https://api.baseten.co/v1/loops/runs/run1/deactivate",
    )


@pytest.mark.unit
def test_provider_train_resolves_checkpoint_and_deactivates(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A successful run deactivates the trainer and records the checkpoint id."""
    bt, session = client
    trainer = _Trainer()
    trainer._deployment = types.SimpleNamespace(kind="dedicated")
    sdk = _fake_sdk(trainer)
    _write_sft(tmp_path / "sft.jsonl", 2)
    session.request.side_effect = [
        _response(200, {"supported_models": [{"model_name": "b"}]}),
        _response(200, {}),
        _response(200, {"checkpoints": [{"id": "ckpt1", "run_id": "run1"}]}),
    ]
    with patch.object(baseten, "_loops", sdk):
        result = BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=False,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    capabilities, deactivate, lookup = session.request.call_args_list
    assert capabilities.args[1].endswith("/loops/capabilities")
    assert deactivate.args[:2] == (
        "POST",
        "https://api.baseten.co/v1/loops/runs/run1/deactivate",
    )
    assert lookup.kwargs["params"] == {
        "checkpoint_path": "bt://loops:run1/sampler_weights/m"
    }
    assert result.model == "bt://loops:run1/sampler_weights/m"
    assert result.ids["baseten_checkpoint"] == "ckpt1"
    assert result.ids["baseten_checkpoint_name"] == "m"
    create = sdk._service.create_lora_training_client
    assert create.call_args.kwargs["scope"] == "dedicated"
    assert result.ids["baseten_loops"] == "dedicated"


@pytest.mark.unit
def test_resolve_loops_mode_prefers_serverless_for_catalog_models() -> None:
    """Auto picks serverless only for models Baseten serves serverless."""
    assert resolve_loops_mode("auto", "Qwen/Qwen3.6-35B-A3B") == "serverless"
    assert resolve_loops_mode("auto", "Qwen/Qwen3.5-9B") == "dedicated"
    assert resolve_loops_mode("dedicated", "Qwen/Qwen3.6-35B-A3B") == (
        "dedicated"
    )
    assert resolve_loops_mode("serverless", "Qwen/Qwen3.5-9B") == "serverless"
    with pytest.raises(BasetenError, match="--loops"):
        resolve_loops_mode("spot", "Qwen/Qwen3.5-9B")


@pytest.mark.unit
def test_provider_rejects_unknown_loops_mode(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A bad mode fails at construction, before any network call."""
    bt, _ = client
    with pytest.raises(BasetenError, match="--loops"):
        BasetenProvider(bt, loops_mode="spot")


@pytest.mark.unit
def test_run_sft_passes_scope_to_the_sdk(tmp_path: Path) -> None:
    """The requested capacity reaches create_lora_training_client."""
    trainer = _Trainer()
    trainer._deployment = types.SimpleNamespace(kind="serverless")
    sdk = _fake_sdk(trainer)
    sft = tmp_path / "sft.jsonl"
    _write_sft(sft, 1)
    with patch.object(baseten, "_loops", sdk):
        result = run_sft(
            sdk._service,
            sft_path=sft,
            eval_path=tmp_path / "missing.jsonl",
            base_model="Qwen/Qwen3.6-35B-A3B",
            output_model="m1",
            lora_rank=16,
            epochs=1,
            max_seq_len=512,
            on_progress=lambda _: None,
            deactivate=lambda _: None,
            scope="serverless",
        )
    create = sdk._service.create_lora_training_client
    assert create.call_args.kwargs["scope"] == "serverless"
    assert result["loops"] == "serverless"


@pytest.mark.unit
def test_provider_auto_falls_back_to_dedicated_when_serverless_refuses(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """In auto mode a serverless provisioning failure retries on dedicated."""
    bt, session = client
    trainer = _Trainer()
    sdk = _fake_sdk(trainer)
    sdk._service.session_id = "sess1"
    sdk._service.create_lora_training_client.side_effect = [
        RuntimeError("serverless cannot serve this run"),
        trainer,
    ]
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.side_effect = [
        _caps(**{"Qwen/Qwen3.6-35B-A3B": True}),
        _response(200, {"runs": []}),
        _response(200, {}),
        _response(200, {"checkpoints": [{"id": "ckpt1", "run_id": "run1"}]}),
    ]
    progress: list[str] = []
    with patch.object(baseten, "_loops", sdk):
        result = BasetenProvider(bt, loops_mode="auto").train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="Qwen/Qwen3.6-35B-A3B",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=progress.append,
            record=lambda **_: None,
        )
    scopes = [
        c.kwargs["scope"]
        for c in sdk._service.create_lora_training_client.call_args_list
    ]
    assert scopes == ["serverless", "dedicated"]
    assert result.ids["baseten_loops"] == "dedicated"
    assert any("falling back" in line for line in progress)


@pytest.mark.unit
def test_provider_forced_serverless_does_not_fall_back(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """--loops serverless surfaces the refusal instead of spending on a GPU."""
    bt, session = client
    sdk = _fake_sdk(_Trainer())
    sdk._service.session_id = "sess1"
    sdk._service.create_lora_training_client.side_effect = RuntimeError(
        "no serverless capacity"
    )
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.return_value = _response(200, {"runs": []})
    with (
        patch.object(baseten, "_loops", sdk),
        pytest.raises(LoopsProvisioningError, match="no serverless"),
    ):
        BasetenProvider(bt, loops_mode="serverless").train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="Qwen/Qwen3.5-9B",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    assert sdk._service.create_lora_training_client.call_count == 1


@pytest.mark.unit
def test_serverless_models_reads_the_live_flag(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """The per-model serverless flag from /loops/capabilities wins."""
    bt, session = client
    session.request.return_value = _caps(
        **{"Qwen/Qwen3.5-9B": False, "Qwen/Qwen3.6-35B-A3B": True}
    )
    assert bt.serverless_models() == frozenset({"Qwen/Qwen3.6-35B-A3B"})
    assert session.request.call_args.args[:2] == (
        "GET",
        "https://api.baseten.co/v1/loops/capabilities",
    )
    session.request.return_value = _response(
        200, {"supported_models": [{"model_name": "x", "enabled": True}]}
    )
    assert bt.serverless_models() is None


@pytest.mark.unit
def test_provider_auto_trusts_live_capabilities_over_the_catalog(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A model Baseten reports as serverless trains serverless, catalog or not."""
    bt, session = client
    trainer = _Trainer()
    sdk = _fake_sdk(trainer)
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.side_effect = [
        _caps(**{"Qwen/Qwen3.5-9B": True}),
        _response(200, {}),
        _response(200, {"checkpoints": [{"id": "ckpt1", "run_id": "run1"}]}),
    ]
    with patch.object(baseten, "_loops", sdk):
        result = BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="Qwen/Qwen3.5-9B",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    create = sdk._service.create_lora_training_client
    assert create.call_args.kwargs["scope"] == "serverless"
    assert result.ids["baseten_loops"] == "serverless"


@pytest.mark.unit
def test_provider_forced_serverless_fails_early_when_not_enabled(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """--loops serverless on a dedicated-only model errors before provisioning."""
    bt, session = client
    sdk = _fake_sdk(_Trainer())
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.return_value = _caps(**{"Qwen/Qwen3.5-9B": False})
    with (
        patch.object(baseten, "_loops", sdk),
        pytest.raises(BasetenError, match="not serverless-enabled"),
    ):
        BasetenProvider(bt, loops_mode="serverless").train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="Qwen/Qwen3.5-9B",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )
    sdk._service.create_lora_training_client.assert_not_called()


@pytest.mark.unit
def test_deactivate_failure_does_not_mask_training_result(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A teardown error is reported and the checkpoint is still returned."""
    bt, session = client
    sdk = _fake_sdk(_Trainer())
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.side_effect = [
        _response(200, {}),
        _response(500, {"error": "blip"}),
        _response(200, {"checkpoints": [{"id": "ckpt1"}]}),
    ]
    notes: list[str] = []
    with patch.object(baseten, "_loops", sdk):
        result = BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=notes.append,
            record=lambda **_: None,
        )
    assert result.ids["baseten_checkpoint"] == "ckpt1"
    assert any("could not deactivate" in n for n in notes)


@pytest.mark.unit
def test_encode_rejects_non_prefix_templates() -> None:
    """A template whose prompt rendering is not a prefix of the full one fails loudly."""

    class _Odd(_Tokenizer):
        def apply_chat_template(
            self, messages: list, *, tokenize: bool, add_generation_prompt: bool
        ) -> str:
            text = super().apply_chat_template(
                messages,
                tokenize=tokenize,
                add_generation_prompt=add_generation_prompt,
            )
            return f"X{text}" if add_generation_prompt else text

    messages = [
        {"role": "user", "content": "ab"},
        {"role": "assistant", "content": "xy"},
    ]
    with pytest.raises(BasetenError, match="loss mask"):
        encode_sft_example(_Odd(), messages, max_seq_len=100)


@pytest.mark.unit
def test_provider_train_requires_sdk(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """Without the extra installed the error names the install command."""
    bt, _ = client
    with (
        patch.object(baseten, "_loops", None),
        pytest.raises(BasetenError, match=r"arize-ax-cli\[baseten\]"),
    ):
        BasetenProvider(bt).train(
            tmp_path / "a",
            tmp_path / "b",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **_: None,
        )


@pytest.mark.unit
def test_pick_instance_type_prefers_smallest_single_h100(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """One-GPU H100 instances win, smallest GPU memory first."""
    bt, session = client
    session.request.return_value = _response(
        200,
        {
            "instance_types": [
                {"id": "cpu", "gpu_count": 0, "gpu_type": None},
                {
                    "id": "mig",
                    "gpu_count": 1,
                    "gpu_type": "H100-40GB",
                    "gpu_memory_limit_mib": 40960,
                },
                {
                    "id": "h100x2",
                    "gpu_count": 2,
                    "gpu_type": "H100",
                    "gpu_memory_limit_mib": 160000,
                },
                {
                    "id": "b200",
                    "gpu_count": 1,
                    "gpu_type": "B200",
                    "gpu_memory_limit_mib": 180000,
                },
                {
                    "id": "h100",
                    "gpu_count": 1,
                    "gpu_type": "H100",
                    "gpu_memory_limit_mib": 80000,
                },
            ]
        },
    )
    assert bt.pick_instance_type() == "h100"
    assert bt.pick_instance_type(prefer="B200") == "b200"


@pytest.mark.unit
def test_deploy_waits_for_active_and_builds_served_model(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """Deploy posts the checkpoint, polls the deployment, returns the route."""
    bt, session = client
    session.request.side_effect = [
        _response(
            200,
            {
                "instance_types": [
                    {
                        "id": "h100",
                        "gpu_count": 1,
                        "gpu_type": "H100",
                        "gpu_memory_limit_mib": 80000,
                    }
                ]
            },
        ),
        _response(200, {"model_id": "mod1", "deployment_id": "dep1"}),
        _response(200, {"status": "DEPLOYING"}),
        _response(200, {"status": "ACTIVE"}),
    ]
    recorded: list[dict] = []
    with patch("ax.post_train.baseten.time.sleep"):
        result = BasetenProvider(bt).deploy(
            "bt://loops:run1/sampler_weights/m",
            deployment_id=None,
            ids={
                "trained_model": "bt://loops:run1/sampler_weights/m",
                "baseten_checkpoint": "ckpt1",
                "baseten_checkpoint_name": "m",
            },
            on_progress=lambda _: None,
            record=lambda **ids: recorded.append(ids),
        )
    assert recorded == [
        {
            "deployment_id": "dep1",
            "served_model": "mod1/dep1#m",
            "baseten_model_id": "mod1",
        }
    ]
    deploy_call = session.request.call_args_list[1]
    assert deploy_call.kwargs["json"] == {
        "checkpoint_ids": ["ckpt1"],
        "model_name": "post-train-m",
        "instance_type_id": "h100",
        "hf_secret_name": "hf_access_token",
    }
    assert result.deployment_id == "dep1"
    assert result.served_model == "mod1/dep1#m"
    assert result.ids == {"baseten_model_id": "mod1"}


@pytest.mark.unit
def test_deploy_ignores_cached_checkpoint_for_a_different_model(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """An explicit bt:// path wins over the checkpoint the manifest cached."""
    bt, session = client
    session.request.side_effect = [
        _response(200, {"checkpoints": [{"id": "ckptB"}]}),
        _response(
            200,
            {
                "instance_types": [
                    {"id": "h100", "gpu_count": 1, "gpu_type": "H100"}
                ]
            },
        ),
        _response(200, {"model_id": "mod2", "deployment_id": "dep2"}),
        _response(200, {"status": "ACTIVE"}),
    ]
    result = BasetenProvider(bt).deploy(
        "bt://loops:run2/sampler_weights/b",
        deployment_id=None,
        ids={
            "trained_model": "bt://loops:run1/sampler_weights/a",
            "baseten_checkpoint": "ckptA",
            "baseten_checkpoint_name": "a",
        },
        on_progress=lambda _: None,
        record=lambda **_: None,
    )
    lookup = session.request.call_args_list[0]
    assert lookup.kwargs["params"]["checkpoint_path"].endswith("/b")
    deploy_body = session.request.call_args_list[2].kwargs["json"]
    assert deploy_body["checkpoint_ids"] == ["ckptB"]
    assert deploy_body["model_name"] == "post-train-b"
    assert result.served_model == "mod2/dep2#b"


@pytest.mark.unit
def test_wait_deployment_raises_on_failure(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A failed deployment surfaces its status instead of polling forever."""
    bt, session = client
    session.request.return_value = _response(200, {"status": "DEPLOY_FAILED"})
    with pytest.raises(BasetenError, match="DEPLOY_FAILED"):
        bt.wait_deployment("mod1", "dep1")


@pytest.mark.unit
def test_undeploy_deletes_the_deployment(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """Undeploy deletes one deployment under the manifest's model."""
    bt, session = client
    session.request.return_value = _response(200)
    BasetenProvider(bt).undeploy("dep1", {"baseten_model_id": "mod1"})
    assert session.request.call_args.args[:2] == (
        "DELETE",
        "https://api.baseten.co/v1/models/mod1/deployments/dep1",
    )
    with pytest.raises(BasetenError, match="baseten_model_id"):
        BasetenProvider(bt).undeploy("dep1", {})


@pytest.mark.unit
def test_chat_targets_the_deployment_route(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """Chat hits the per-deployment OpenAI route with the checkpoint as model."""
    bt, session = client
    session.request.return_value = _response(
        200,
        {
            "choices": [{"message": {"content": "hi"}}],
            "usage": {"prompt_tokens": 3},
        },
    )
    text, usage = bt.chat("mod1/dep1#m", [{"role": "user", "content": "x"}])
    call = session.request.call_args
    assert call.args == (
        "POST",
        "https://model-mod1.api.baseten.co/deployment/dep1/sync/v1/chat/completions",
    )
    assert call.kwargs["json"]["model"] == "m"
    assert (text, usage) == ("hi", {"prompt_tokens": 3})


@pytest.mark.unit
def test_parse_served_model_rejects_other_shapes() -> None:
    """Fireworks-style ids are not accepted by the Baseten provider."""
    assert parse_served_model("a/b#c") == ("a", "b", "c")
    with pytest.raises(BasetenError):
        parse_served_model("accounts/acme/models/m#dep1")


@pytest.mark.unit
def test_http_error_raises(client: tuple[BasetenClient, MagicMock]) -> None:
    """Non-2xx responses become BasetenError with the status attached."""
    bt, session = client
    session.request.return_value = _response(403, {"error": "nope"})
    with pytest.raises(BasetenError) as excinfo:
        bt.list_instance_types()
    assert excinfo.value.status == 403


@pytest.mark.unit
def test_estimate_sft_cost_is_gpu_minute_based() -> None:
    """Dedicated cost grows with tokens but always includes provisioning."""
    base = estimate_sft_cost(0, 1)
    assert base == pytest.approx(10 * 0.10833)
    assert estimate_sft_cost(2_000_000, 2) > base
    assert "Dedicated" in cost_note()
    assert "not in Baseten's serverless catalog" in cost_note()


@pytest.mark.unit
def test_estimate_sft_cost_serverless_is_per_token() -> None:
    """Serverless bills training tokens at the model's catalog rate."""
    model = "Qwen/Qwen3.6-35B-A3B"
    assert estimate_sft_cost(0, 1, base_model=model) == 0
    assert estimate_sft_cost(2_000_000, 2, base_model=model) == (
        pytest.approx(4 * 1.71)
    )
    forced = estimate_sft_cost(
        2_000_000, 1, base_model="Qwen/Qwen3.5-9B", mode="serverless"
    )
    assert forced == pytest.approx(2 * 11.66)
    assert "Serverless Loops" in cost_note(base_model=model)


@pytest.mark.unit
def test_provider_train_deactivates_orphaned_run_when_provisioning_fails(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A provisioning timeout still shuts down the run Baseten created."""
    bt, session = client
    sdk = _fake_sdk(_Trainer())
    sdk._service.session_id = "sess1"
    sdk._service.create_lora_training_client.side_effect = TimeoutError(
        "did not become ready"
    )
    _write_sft(tmp_path / "sft.jsonl", 1)
    runs = {
        "runs": [
            {
                "id": "orphan",
                "session_id": "sess1",
                "status": {"name": "ACTIVE"},
            },
            {
                "id": "old",
                "session_id": "sess1",
                "status": {"name": "INACTIVE"},
            },
            {
                "id": "other",
                "session_id": "sess2",
                "status": {"name": "ACTIVE"},
            },
        ]
    }
    session.request.side_effect = [
        _response(200, {}),
        _response(200, runs),
        _response(200, {}),
    ]
    progress: list[str] = []
    with (
        patch.object(baseten, "_loops", sdk),
        pytest.raises(BasetenError, match="provisioning failed"),
    ):
        BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=progress.append,
            record=lambda **_: None,
        )
    assert session.request.call_args.args[:2] == (
        "POST",
        "https://api.baseten.co/v1/loops/runs/orphan/deactivate",
    )
    assert any("orphan" in line for line in progress)


@pytest.mark.unit
def test_request_exception_becomes_baseten_error(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A connection failure surfaces as BasetenError with the URL."""
    bt, session = client
    session.request.side_effect = __import__("requests").ConnectionError("x")
    with pytest.raises(BasetenError, match="instance_types"):
        bt.list_instance_types()


@pytest.mark.unit
def test_deploy_deletes_the_model_when_the_wait_fails(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A deployment that never goes ACTIVE is torn down so it stops billing."""
    bt, session = client
    session.request.side_effect = [
        _response(
            200,
            {
                "instance_types": [
                    {"id": "h100", "gpu_count": 1, "gpu_type": "H100"}
                ]
            },
        ),
        _response(200, {"model_id": "mod1", "deployment_id": "dep1"}),
        _response(200, {"status": "DEPLOY_FAILED"}),
        _response(200),
    ]
    recorded: list[dict] = []
    with pytest.raises(
        BasetenError, match=r"DEPLOY_FAILED.*Deleted deployment dep1"
    ):
        BasetenProvider(bt).deploy(
            "bt://loops:run1/sampler_weights/m",
            deployment_id=None,
            ids={
                "trained_model": "bt://loops:run1/sampler_weights/m",
                "baseten_checkpoint": "ckpt1",
                "baseten_checkpoint_name": "m",
            },
            on_progress=lambda _: None,
            record=lambda **ids: recorded.append(ids),
        )
    assert session.request.call_args.args[:2] == (
        "DELETE",
        "https://api.baseten.co/v1/models/mod1/deployments/dep1",
    )
    assert recorded[0]["deployment_id"] == "dep1"
    assert recorded[-1] == {
        "deployment_id": None,
        "served_model": None,
        "baseten_model_id": None,
    }


@pytest.mark.unit
def test_undeploy_refuses_a_deployment_the_manifest_did_not_record(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """Deleting by model must not remove a model behind some other deployment."""
    bt, session = client
    ids = {"baseten_model_id": "mod1", "deployment_id": "dep1"}
    with pytest.raises(BasetenError, match="dep9"):
        BasetenProvider(bt).undeploy("dep9", ids)
    session.request.assert_not_called()
    session.request.return_value = _response(200)
    BasetenProvider(bt).undeploy("dep1", ids)
    session.request.assert_called_once()


@pytest.mark.unit
def test_provider_train_keeps_the_result_when_checkpoint_lookup_fails(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A failed checkpoint lookup after a paid run is a warning, not an error."""
    bt, session = client
    trainer = _Trainer()
    sdk = _fake_sdk(trainer)
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.side_effect = [
        _caps(),
        _response(200, {}),
        _response(500, {"error": "boom"}),
    ]
    notes: list[str] = []
    with patch.object(baseten, "_loops", sdk):
        result = BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=notes.append,
            record=lambda **_: None,
        )
    assert result.completed
    assert result.model == "bt://loops:run1/sampler_weights/m"
    assert result.ids["baseten_checkpoint"] is None
    assert any("checkpoint lookup failed" in n for n in notes)


@pytest.mark.unit
def test_wait_deployment_retries_transient_poll_errors(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A blip mid-poll does not fail (and so tear down) a healthy deployment."""
    bt, session = client
    session.request.side_effect = [
        __import__("requests").ConnectionError("blip"),
        _response(503, {"error": "busy"}),
        _response(429, {"error": "slow down"}),
        _response(200, {"status": "ACTIVE"}),
    ]
    with patch("ax.post_train.baseten.time.sleep"):
        dep = bt.wait_deployment("mod1", "dep1")
    assert dep["status"] == "ACTIVE"
    session.request.side_effect = [_response(404, {"error": "gone"})]
    with pytest.raises(BasetenError, match="404"):
        bt.wait_deployment("mod1", "dep1")


@pytest.mark.unit
def test_train_records_the_run_id_before_the_first_step(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """The Loops run id reaches the manifest before any step can fail."""
    bt, session = client
    trainer = _Trainer()
    recorded: list[dict] = []

    def _fail(*_: object, **__: object) -> None:
        assert recorded, "run id must be recorded before training starts"
        raise RuntimeError("oom")

    trainer.forward_backward = _fail  # type: ignore[method-assign, assignment]
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.return_value = _response(200, {})
    with (
        patch.object(baseten, "_loops", _fake_sdk(trainer)),
        pytest.raises(RuntimeError, match="oom"),
    ):
        BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=lambda **ids: recorded.append(ids),
        )
    assert recorded[0]["baseten_run"] == "run1"
    assert recorded[0]["train_state"] == "RUNNING"


@pytest.mark.unit
def test_resume_train_deactivates_a_run_left_active(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """An interrupted run is shut down; a finished one is left alone."""
    bt, session = client
    session.request.side_effect = [
        _response(
            200,
            {
                "runs": [
                    {"id": "run1", "status": {"name": "ACTIVE"}},
                    {"id": "run2", "status": {"name": "ACTIVE"}},
                ]
            },
        ),
        _response(200, {}),
    ]
    provider = BasetenProvider(bt)
    assert (
        provider.resume_train({"baseten_run": "run1"}, on_progress=print)
        is None
    )
    assert session.request.call_args.args[:2] == (
        "POST",
        "https://api.baseten.co/v1/loops/runs/run1/deactivate",
    )
    session.request.reset_mock()
    done = {"baseten_run": "run1", "trained_model": "bt://x/m"}
    assert provider.resume_train(done, on_progress=print) is None
    session.request.assert_not_called()


@pytest.mark.unit
def test_undeploy_treats_a_missing_deployment_as_gone(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A 404 on delete means nothing is billing; other errors still raise."""
    bt, session = client
    ids = {"baseten_model_id": "mod1", "deployment_id": "dep1"}
    session.request.return_value = _response(404, {"error": "not found"})
    BasetenProvider(bt).undeploy("dep1", ids)
    session.request.return_value = _response(500, {"error": "boom"})
    with pytest.raises(BasetenError, match="500"):
        BasetenProvider(bt).undeploy("dep1", ids)


@pytest.mark.unit
def test_malformed_responses_raise_baseten_error(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """Non-JSON bodies and empty completions surface as provider errors."""
    bt, session = client
    html = _response(200, {})
    html.json.side_effect = ValueError("no json")
    html.text = "<html>gateway</html>"
    session.request.return_value = html
    with pytest.raises(BasetenError, match="non-JSON") as caught:
        bt.list_instance_types()
    assert caught.value.transient
    session.request.return_value = _response(200, {"choices": []})
    with pytest.raises(BasetenError, match="no completion"):
        bt.chat("mod1/dep1#m", [{"role": "user", "content": "hi"}])


@pytest.mark.unit
def test_deploy_without_ids_in_the_response_points_at_the_dashboard(
    client: tuple[BasetenClient, MagicMock],
) -> None:
    """A deploy response missing its ids cannot be recorded, so it says so."""
    bt, session = client
    session.request.side_effect = [
        _response(
            200,
            {
                "instance_types": [
                    {"id": "h100", "gpu_count": 1, "gpu_type": "H100"}
                ]
            },
        ),
        _response(200, {"model_id": "mod1"}),
    ]
    recorded: list[dict] = []
    with pytest.raises(BasetenError, match="Baseten dashboard"):
        BasetenProvider(bt).deploy(
            "bt://loops:run1/sampler_weights/m",
            deployment_id=None,
            ids={
                "trained_model": "bt://loops:run1/sampler_weights/m",
                "baseten_checkpoint": "ckpt1",
                "baseten_checkpoint_name": "m",
            },
            on_progress=lambda _: None,
            record=lambda **ids: recorded.append(ids),
        )
    assert recorded == []


@pytest.mark.unit
def test_trainer_is_deactivated_when_recording_its_id_fails(
    tmp_path: Path, client: tuple[BasetenClient, MagicMock]
) -> None:
    """A manifest write that fails must not strand a billing trainer."""
    bt, session = client
    _write_sft(tmp_path / "sft.jsonl", 1)
    session.request.return_value = _response(200, {})

    def _record(**_: object) -> None:
        raise OSError("disk full")

    with (
        patch.object(baseten, "_loops", _fake_sdk(_Trainer())),
        pytest.raises(BasetenError, match="disk full"),
    ):
        BasetenProvider(bt).train(
            tmp_path / "sft.jsonl",
            tmp_path / "sft_eval.jsonl",
            base_model="b",
            output_model="m",
            lora_rank=8,
            epochs=1,
            max_context=128,
            wait=True,
            on_progress=lambda _: None,
            record=_record,
        )
    assert session.request.call_args.args[:2] == (
        "POST",
        "https://api.baseten.co/v1/loops/runs/run1/deactivate",
    )
