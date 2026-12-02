HISTORY_BYTES = 14_000
REPLY_BYTES = 2_400
ROUTER_REPLY_BYTES = 600
TURN_OVERHEAD = 64


def _clip(text, byte_limit):
    return text.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")


def task_history(previous, latest):
    # Reserve space for the complete current request before adding older turns.
    remaining = HISTORY_BYTES - len(latest.encode("utf-8")) - TURN_OVERHEAD
    history = []
    for turn in previous:
        question = turn["question"]
        reply_budget = min(REPLY_BYTES, remaining - len(question.encode("utf-8")) - TURN_OVERHEAD)
        if reply_budget < 8:
            break
        reply = _clip(turn["reply"], reply_budget)
        history.extend([{"role": "assistant", "content": reply}, {"role": "user", "content": question}])
        remaining -= len(question.encode("utf-8")) + len(reply.encode("utf-8")) + TURN_OVERHEAD
    return [*reversed(history), {"role": "user", "content": latest}]


def router_history(history):
    return [
        {**turn, "content": _clip(turn["content"], ROUTER_REPLY_BYTES)}
        for turn in history[-5:-1]
    ]
