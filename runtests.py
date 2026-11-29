#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""Run the standard coverage suites or validate and run focused tests."""

import os
import sys

from openwisp_utils.test.runner import (
    InvalidTestArgument,
    compile_test_label_pattern,
    prepare_focused_django_tests,
    validate_test_labels,
)

sys.path.insert(0, "tests")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "openwisp2.settings")


def run_focused_tests(arguments):
    import django

    sample_module = "openwisp2.sample_users.tests"
    pattern = compile_test_label_pattern(
        module_roots=(
            "openwisp_users.tests",
            "testapp.tests",
            "openwisp_users.tests.test_api",
        ),
        exact_modules=(
            sample_module,
            "openwisp_users.tests",
            "testapp.tests",
            "testapp.tests.tests",
        ),
        allow_subpackages=True,
    )
    try:
        labels = prepare_focused_django_tests(
            arguments, pattern, sample_module, ("--failfast", "--noinput")
        )
        django.setup()
        validate_test_labels(labels)
    except InvalidTestArgument as error:
        print(error, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    from django.core.management import execute_from_command_line

    if sys.argv[1:2] == ["--focused"]:
        run_focused_tests(sys.argv[2:])
        execute_from_command_line(sys.argv)
        sys.exit(0)

    args = sys.argv
    args.insert(1, "test")
    if not os.environ.get("SAMPLE_APP", False):
        args.insert(2, "openwisp_users")
        args.insert(3, "testapp.tests")
    else:
        args.insert(2, "openwisp2")
        args.insert(3, "testapp.tests")
    execute_from_command_line(args)
