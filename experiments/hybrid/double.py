"""One fixed synthetic operation. Only the provider request crosses stdin."""
import json
import sys


def solve(body):
    if "input" in body:
        if body["store"] is not False:
            raise ValueError("store")
        message, = body["input"]
    else:
        message, = body["messages"]
    part, = message["content"]
    task = json.loads(part["text"])
    if (set(task) != {"targets", "context", "text"} or task["targets"] != ["t"]
            or task["context"] != ["x", "y"]):
        raise ValueError("scope")
    data = json.loads(task["text"])
    if set(data) != {"x", "y", "operation"} or data["operation"] not in ("+", "*"):
        raise ValueError("input")
    x, y = int(data["x"]), int(data["y"])
    return {"t": str(x*y if data["operation"] == "*" else x+y)}


if __name__ == "__main__":
    json.dump(solve(json.load(sys.stdin)), sys.stdout)
