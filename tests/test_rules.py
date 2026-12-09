import json
import os
import tempfile
import unittest

from sclang_lint.parser import parse
from sclang_lint.rules import lint
from sclang_lint.symbols import ClassLibrary


def library(classes):
    """A ClassLibrary loaded from a dump that holds Object and `classes`."""
    dump = {
        "version": 1,
        "classes": [{"name": "Object", "parent": None, "instMethods": [{"name": "postln", "argNames": ["this"]}]}]
        + classes,
    }
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "classlib.json")
        with open(path, "w") as file:
            json.dump(dump, file)
        return ClassLibrary.load(path)


def messages(source, lib, code):
    """The messages of the `code` diagnostics that linting `source` gives."""
    program, diagnostics = parse(source, "test.scd")
    lint(program, diagnostics, library=lib)
    return [d.message for d in diagnostics if d.code == code]


class UnusedArgumentTest(unittest.TestCase):
    def test_arguments_before_a_read_one_are_not_reported(self):
        source = "(\nf = { |msg, time, from, extra| from };\n)\n"
        self.assertEqual(messages(source, ClassLibrary(), "unused-arg"), ["unused argument 'extra'"])


class UnknownMethodTest(unittest.TestCase):
    def test_a_this_call_in_a_class_missing_from_the_library_is_not_reported(self):
        source = "Foo {\n\tbar { ^this.baz }\n}\n"
        self.assertEqual(messages(source, library([]), "unknown-method"), [])

    def test_a_call_on_the_result_of_a_class_with_only_class_methods_is_not_reported(self):
        objects = {"name": "Objects", "parent": "Object", "classMethods": [{"name": "document", "argNames": ["this", "uri"]}]}
        source = '(\nObjects.document("x").quuid;\n)\n'
        self.assertEqual(messages(source, library([objects]), "unknown-method"), [])


if __name__ == "__main__":
    unittest.main()
