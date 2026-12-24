"""Starts Freefall's engine unchanged, except for what it tells the model on Linux.

Freefall can run `open "Name"` and `open "https://..."`, but its Linux prompt never mentions it, so models hunt through
the app launcher instead. This adds those lines, like the ones Freefall's Mac app gets.
"""
import os
import sys

from freefall.brain import loop, prompt
from freefall.server import dispatch

OLD = '- Press win (the Super key) to open the app search, ctrl+l'
NEW = '''- To open an app, or switch to it, write open "Name" (open "firefox", open "dolphin"), once. Never use win or the app launcher for that. End the turn after it.
{style}
- To write an email in Gmail do not look for the boxes: open the finished draft in one line, open "https://mail.google.com/mail/?view=cm&fs=1&to=ann%40example.com&su=The%20subject&body=The%20text" (%40 is @, %20 is a space; leave out what the user did not give). "Call it X" means the subject. Then end the turn, check the draft in the screenshot, and only if the user asked to send it: click Send, or press ctrl+return. When the draft is gone, write done.
- As soon as the screenshot shows what the user asked for, write done. Never start over or repeat commands listed under "Confirmed commands".
- If a click changed nothing, do not repeat it: aim somewhere else or use the keyboard.
- If a page asks to prove you are human (a checkbox, "unusual traffic", picture puzzles), never touch it: tell the user with say, then write done.
- Useful shortcuts: ctrl+l'''
STYLES = {
    # works visibly, like a person
    "mouse": '''- Inside an app work with the mouse and keyboard: click what you need, then type. To search the web: press ctrl+t for a new tab if the browser already shows a page, click the address bar, type the words, press return. For pictures then click "Images" above the results.''',
    # quicker, but you see less happening
    "links": '''- To visit a site or search the web, open the address in one line instead of typing into the browser: open "https://www.google.com/search?q=red+cars" for a search, open "https://www.google.com/search?udm=2&q=red+cars" for images. If the user names a browser, open that first.''',
}


def teach():
    text = prompt._PROMPTS["linux"]
    if OLD not in text or "wait MS " not in text:
        print("This Freefall version words its Linux prompt differently; using it as it is", file=sys.stderr)
        return
    style = os.environ.get("FREEFALL_GUI_STYLE", "mouse")
    text = text.replace(OLD, NEW.replace("{style}", STYLES.get(style, STYLES["mouse"])), 1)
    what = 'open "Name" or open "https://example.com"   (an app, or a web page)' if style == "links" else 'open "Name"               (open an app or switch to it)'
    prompt._PROMPTS["linux"] = text.replace("wait MS ", what + "\nwait MS ", 1)


def remind():
    """Small models lose track of what they already did and start the task again. Say it last, where they heed it."""
    usual = loop.build_context

    def build_context(**k):
        if k.get("confirmed") and not k.get("guide"):
            k["hints"] = [*(k.get("hints") or []), "The confirmed commands above already ran. Do not start again from the first one. If the "
                          'screenshot shows what the user asked for, reply with only: done "short summary". Otherwise write the next step.']
        return usual(**k)
    loop.build_context = build_context


def forgive():
    """In Full control the engine ends the task on any refused line. A few kinds are harmless, as nothing was clicked or
    typed: an app that isn't installed, a line that made no sense, or a step that was already done. Tell the model and let it try again (twice in a
    row at most). Everything else, safety refusals and Stop included, still ends the task."""
    hints = {"open_not_found": 'no app has that name on this computer. Try its usual name, or for a website write open "https://..."',
             "bad_command": "that line can't be used here. Write it exactly as the command list shows, or do it another way."}
    hints["already_open"] = ("that is already open and in front, so nothing was opened again. Look at the screenshot: if it shows what the "
                             "user asked for write done, otherwise take the NEXT step inside this window.")
    hints["going_in_circles"] = ("you keep repeating the same steps. If the screenshot shows what the user asked for write done, "
                                 "otherwise try something different.")
    usual = dispatch.recoverable

    def recoverable(error, mode):
        if mode == "drive" and isinstance(error, str):
            return hints.get(error.split(":")[0].strip())
        return usual(error, mode)
    dispatch.recoverable = recoverable


if __name__ == "__main__":
    from freefall.cli import main
    teach()
    remind()
    forgive()
    sys.argv[0] = "freefall"
    sys.exit(main())
