"""Read and select the active editor's query through Windows UI Automation."""

from comtypes.client import CreateObject, GetModule
from comtypes import COMError


class WindowsText:
    def __init__(self):
        self.api = GetModule("UIAutomationCore.dll")
        self.automation = CreateObject(
            self.api.CUIAutomation, interface=self.api.IUIAutomation)

    def focus_path(self):
        path = []
        try:
            element = self.automation.GetFocusedElement()
            walker = self.automation.RawViewWalker
            for _ in range(16):
                if not element:
                    break
                path.append({
                    "name": element.CurrentName,
                    "automation_id": element.CurrentAutomationId,
                    "class_name": element.CurrentClassName,
                    "control_type": element.CurrentControlType,
                })
                element = walker.GetParentElement(element)
        except COMError:
            pass
        return path

    def query(self, trigger):
        api = self.api
        element = self.automation.GetFocusedElement()
        pattern = element.GetCurrentPattern(api.UIA_TextPattern2Id)
        if pattern:
            active, caret = pattern.QueryInterface(api.IUIAutomationTextPattern2).GetCaretRange()
            if not active:
                return None
        else:
            pattern = element.GetCurrentPattern(api.UIA_TextPatternId)
            if not pattern:
                return None
            selection = pattern.QueryInterface(api.IUIAutomationTextPattern).GetSelection()
            if selection.Length != 1:
                return None
            caret = selection.GetElement(0)
            if caret.CompareEndpoints(api.TextPatternRangeEndpoint_Start, caret,
                                      api.TextPatternRangeEndpoint_End):
                return None

        before = caret.Clone()
        before.MoveEndpointByUnit(api.TextPatternRangeEndpoint_Start,
                                  api.TextUnit_Character, -256)
        span = before.FindText(trigger, True, False)
        if not span:
            return None
        span.MoveEndpointByRange(api.TextPatternRangeEndpoint_End, caret,
                                 api.TextPatternRangeEndpoint_End)
        text = span.GetText(-1)
        if not text.startswith(trigger) or "\n" in text or "\r" in text:
            return None
        prefix = span.Clone()
        prefix.MoveEndpointByRange(api.TextPatternRangeEndpoint_End, span,
                                   api.TextPatternRangeEndpoint_Start)
        prefix.MoveEndpointByUnit(api.TextPatternRangeEndpoint_Start,
                                  api.TextUnit_Character, -1)
        return text[len(trigger):], span, prefix.GetText(-1) == "`", self.caret_position(caret)

    def caret_position(self, caret):
        api = self.api
        try:
            bounds = caret.GetBoundingRectangles()
            if len(bounds) >= 4 and bounds[3] > 0:
                return round(bounds[0]), round(bounds[1] + bounds[3])
            # 部分编辑器不返回零宽光标的矩形，用光标前一个字符的右边缘定位。
            previous = caret.Clone()
            previous.MoveEndpointByUnit(api.TextPatternRangeEndpoint_Start,
                                        api.TextUnit_Character, -1)
            bounds = previous.GetBoundingRectangles()
            if len(bounds) == 4 and bounds[3] > 0:
                return round(bounds[0] + bounds[2]), round(bounds[1] + bounds[3])
        except COMError:
            pass
        return None


if __name__ == "__main__":
    import json
    import time
    from windows import process_name, user32, wintypes

    user32.GetForegroundWindow.restype = wintypes.HWND
    reader = WindowsText()
    previous = None
    while True:
        if process_name(user32.GetForegroundWindow()) == "cursor.exe":
            try:
                path = reader.focus_path()
                if path != previous:
                    print(json.dumps(path, ensure_ascii=False), flush=True)
                    previous = path
            except COMError:
                pass
        time.sleep(0.25)
