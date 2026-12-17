"""Script the four streaming model transports used by the mixed workflow smoke."""
import json
import time


def event(kind, **fields):
    return f"event: {kind}\ndata: {json.dumps(dict(type=kind, **fields))}\n\n"


def data(payload):
    return f"data: {json.dumps(payload)}\n\n"


def agy_response(actor, call, answer):
    part = {"text": answer}
    if call:
        name, args = call
        part = {"functionCall": (
            dict(name="run_command", args=dict(
                CommandLine=args["command"], WaitMsBeforeAsync=30000, toolSummary="fixture"))
            if actor else dict(name="call_mcp_tool", args=dict(
                ServerName="scope", ToolName=name, Arguments=args))
        )}
    return data(dict(
        candidates=[dict(content=dict(role="model", parts=[part]), finishReason="STOP", index=0)],
        usageMetadata=dict(promptTokenCount=17, candidatesTokenCount=1, totalTokenCount=18),
    ))


def mcode_response(model, index, call, answer):
    part = dict(role="assistant", content=answer)
    if call:
        name, args = call
        tool = dict(name=f"mcp__scope__{name}", arguments=json.dumps(args))
        part = dict(role="assistant", tool_calls=[
            dict(index=0, id=f"call_{index}", type="function", function=tool),
        ])

    def chunk(delta, reason):
        return data(dict(
            id=f"req{index}", model=model, object="chat.completion.chunk",
            created=int(time.time()),
            usage=dict(prompt_tokens=15, completion_tokens=2, total_tokens=17,
                       prompt_tokens_details={"cached_tokens": 7}),
            choices=[dict(index=0, delta=delta, finish_reason=reason)],
        ))

    return chunk(part, None) + chunk({}, "tool_calls" if call else "stop") + "data: [DONE]\n\n"


def codex_response(model, index, call, answer):
    response = dict(id=f"resp_{index}", model=model, object="response", status="in_progress", output=[])
    if call:
        name, args = call
        item = dict(id=f"fc_{index}", call_id=f"call_{index}", type="function_call",
                    name=name, namespace="mcp__scope", arguments=json.dumps(args), status="completed")
    else:
        item = dict(id="msg_1", type="message", role="assistant", status="completed",
                    content=[dict(type="output_text", text=answer, annotations=[])])
    completed = dict(response, status="completed", output=[item],
                     usage=dict(input_tokens=3, output_tokens=1, total_tokens=4))
    return (
        event("response.created", response=response)
        + event("response.output_item.added", output_index=0, item=item)
        + event("response.output_item.done", output_index=0, item=item)
        + event("response.completed", response=completed)
    )


def claude_response(model, index, call, answer):
    message = dict(id=f"msg_{index}", type="message", role="assistant", model=model,
                   content=[], stop_reason=None, stop_sequence=None,
                   usage=dict(input_tokens=3, output_tokens=1))
    if call:
        name, args = call
        tool = name if model == "actor" else f"mcp__scope__{name}"
        block = dict(type="tool_use", id=f"toolu_{index}", name=tool, input={})
        delta = dict(type="input_json_delta", partial_json=json.dumps(args))
    else:
        block = dict(type="text", text="")
        delta = dict(type="text_delta", text=answer)
    return (
        event("message_start", message=message)
        + event("content_block_start", index=0, content_block=block)
        + event("content_block_delta", index=0, delta=delta)
        + event("content_block_stop", index=0)
        + event("message_delta", delta=dict(stop_reason="tool_use" if call else "end_turn",
                                           stop_sequence=None), usage=dict(output_tokens=2))
        + event("message_stop")
    )
