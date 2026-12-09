"""Run named unittest modules and fail if any test is skipped.

CI uses this for suites that must execute against a real database: a missing
driver or DSN would otherwise turn every check into a silent skip.

    python run_required_tests.py --path DIR [--path DIR ...] MODULE [MODULE ...]
"""
import argparse
import sys
import unittest


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--path', action='append', default=[], help='prepended to sys.path, in order')
    parser.add_argument('--min-tests', type=int, default=1)
    parser.add_argument('modules', nargs='+')
    args = parser.parse_args()
    sys.path[:0] = args.path
    suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromName(name) for name in args.modules)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    problems = []
    if result.skipped:
        problems.append(f'{len(result.skipped)} required test(s) skipped: ' +
                        '; '.join(f'{test.id()}: {reason}' for test, reason in result.skipped[:5]))
    if result.testsRun < args.min_tests:
        problems.append(f'only {result.testsRun} test(s) ran; expected at least {args.min_tests}')
    for problem in problems:
        print('REQUIRED-TESTS:', problem, file=sys.stderr)
    raise SystemExit(0 if result.wasSuccessful() and not problems else 1)


if __name__ == '__main__':
    main()
