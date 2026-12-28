"""Talk to Jarvis in the terminal.

    python main.py                -> a conversation, type 'exit' to stop
    python main.py "question"     -> ask one thing and exit
"""

import sys

from jarvis import config
from jarvis.brain import ask
from jarvis import web


def show(kind: str, detail: str) -> None:
    if kind == "tool":
        print(f"  [tool] {detail}")
    elif kind == "recipe":
        print(f"  [recipe] {detail}")
    elif kind == "memory":
        print(f"  [memory] {detail}")


def main() -> None:
    if not config.DEEPSEEK_API_KEY:
        print("No API key yet.")
        print(f"Open {config.ROOT / '.env'} and paste your key after DEEPSEEK_API_KEY=")
        return

    history: list = []

    # One-shot mode: python main.py "what is in this folder"
    if len(sys.argv) > 1:
        history.append({"role": "user", "content": " ".join(sys.argv[1:])})
        print(ask(history, on_event=show))
        web.release()
        return

    print("Jarvis is listening. Type 'exit' to stop.\n")
    while True:
        try:
            line = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line.lower() in ("exit", "quit"):
            break
        history.append({"role": "user", "content": line})
        answer = ask(history, on_event=show)
        web.release()  # Ego's control goes back to the user between requests
        print(f"jarvis> {answer}\n")


if __name__ == "__main__":
    main()
