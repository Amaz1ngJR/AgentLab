"""Session usage from persisted model request audit events."""

TOKEN_LABELS = {
    "input_tokens": "输入",
    "output_tokens": "输出",
    "cached_tokens": "缓存读",
    "cache_creation_input_tokens": "缓存写",
    "reasoning_tokens": "推理",
}


def summarize_usage(storage, thread_id: str) -> list[dict]:
    groups = {}
    sequence = 0
    while page := storage.list_runtime_events(thread_id, after_sequence=sequence):
        sequence = page[-1]["sequence"]
        for record in page:
            if record["kind"] != "model.request.finished":
                continue
            event = record["payload"]
            provider = event.get("provider") or "unknown"
            actual = event.get("actual_model")
            requested = event.get("model")
            model = actual or requested or "unknown"
            source = "actual" if actual else "requested" if requested else "unknown"
            purpose = event.get("purpose") or (
                "context_compaction" if event.get("operation") == "native_compaction" else "main"
            )
            attempt = event.get("attempt")
            phase = "unknown"
            if type(attempt) is int and attempt > 0:
                phase = "initial" if attempt == 1 else "retry"
            key = (provider, model, source, purpose, phase)
            if key not in groups:
                groups[key] = dict(provider=provider, model=model, model_source=source,
                                   purpose=purpose, phase=phase, requests=0,
                                   tokens={name: {"total": None, "reported": 0} for name in TOKEN_LABELS})
            group = groups[key]
            group["requests"] += 1
            for name, counter in group["tokens"].items():
                value = event.get(name)
                if type(value) is int and value >= 0:
                    counter["total"] = (counter["total"] or 0) + value
                    counter["reported"] += 1
    return [groups[key] for key in sorted(groups)]
