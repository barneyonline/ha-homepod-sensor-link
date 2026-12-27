"""Synthetic JUnit results without tracebacks, exception details or subtest values."""

from time import monotonic
import unittest
import xml.etree.ElementTree as ET


class Report(unittest.TextTestResult):
    def startTestRun(self) -> None:
        super().startTestRun()
        self.suite = ET.Element("testsuite", name="homepod_sensor_link")

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self.started = monotonic()

    def stopTest(self, test: unittest.TestCase) -> None:
        super().stopTest(test)
        case = ET.SubElement(
            self.suite,
            "testcase",
            classname=f"{type(test).__module__}.{type(test).__name__}",
            name=test._testMethodName,
            time=f"{monotonic() - self.started:.6f}",
        )
        for items, status in ((self.errors, "error"), (self.failures, "failure"), (self.skipped, "skipped")):
            if any(item is test or getattr(item, "test_case", None) is test for item, _ in items):
                ET.SubElement(case, status)
                break
        else:
            if test in self.unexpectedSuccesses:
                ET.SubElement(case, "failure")
            elif any(item is test for item, _ in self.expectedFailures):
                ET.SubElement(case, "skipped")

    def xml(self) -> str:
        self.suite.set("tests", str(len(self.suite)))
        for field, status in (("failures", "failure"), ("errors", "error"), ("skipped", "skipped")):
            self.suite.set(field, str(len(self.suite.findall(f"testcase/{status}"))))
        return ET.tostring(self.suite, encoding="unicode")
