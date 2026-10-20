#! /usr/bin/env python3

"""Run glibc benchmarks several times, keep the best of each measurement,
and compare the results of two runs.

Examples:
  # Run bench-exp and bench-expf of a build tree 5 times each.
  %(prog)s -C ~/build/x86_64-linux-gnu exp expf

  # Save the results, run again after a change, and compare the two.
  %(prog)s -C ~/build/x86_64-linux-gnu -o before.json exp expf
  %(prog)s -C ~/build/x86_64-linux-gnu -o after.json exp expf
  %(prog)s --compare before.json after.json

  # The same in one go, with the build trees before and after the change;
  # the results go to temporary files, kept for --compare and --table.
  %(prog)s -C ~/build/master -C ~/build/patched exp expf

  # The same, printing the results as the tables of --table.
  %(prog)s -C ~/build/master -C ~/build/patched -T x86_64 exp expf

  # Several pairs of build trees, a row of the tables per pair.
  %(prog)s -C ~/build/x86_64-master -C ~/build/x86_64 -T x86_64 \\
      -C ~/build/x86_64-v2-master -C ~/build/x86_64-v2 -T x86_64-v2 \\
      exp expf

  # Run benchmark programs as given, with arguments.
  %(prog)s -n 10 "benchtests/bench-memcpy 64" benchtests/bench-strlen

  # Print commit message tables, one row per build.
  %(prog)s --table x86_64=old.json:new.json x86_64v3=old-v3.json:new-v3.json
"""

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

# Exit status of a benchmark whose function the build does not support.
UNSUPPORTED = 77

# The rpath-dirs of Makeconfig, where the test programs find the libraries.
RPATH_DIRS = ('math', 'elf', 'dlfcn', 'nss', 'nis', 'rt', 'resolv', 'mathvec',
              'support', 'misc', 'debug')

# Measurements a higher value is better for; lower is better for the rest.
HIGHER_IS_BETTER = ('throughput', 'max-throughput', 'min-throughput')

# Fields that are not timings, left out of the tables and comparisons.
HIDDEN_FIELDS = ('duration', 'iterations', 'max-throughput', 'min-throughput',
                 'length', 'alignment', 'align1', 'align2')

# Column order of the timings, the rest following alphabetically.
FIELD_ORDER = ('reciprocal-throughput', 'latency', 'mean', 'min', 'max')

BASE_VARIANT = '<base>'


class Error(Exception):
  """A fatal error, reported to the user."""


class bcolors:
  OKGREEN = '\033[92m'
  WARNING = '\033[93m'
  FAIL = '\033[91m'
  BOLD = '\033[1m'
  ENDC = '\033[0m'


USE_COLOR = False

def colorize(text, color):
  if not USE_COLOR:
    return text
  return color + text + bcolors.ENDC

def format_duration(seconds):
  seconds = int(round(seconds))
  h, rem = divmod(seconds, 3600)
  m, s = divmod(rem, 60)
  if h:
    return '%dh%02dm%02ds' % (h, m, s)
  if m:
    return '%dm%02ds' % (m, s)
  return '%ds' % s

def format_number(value):
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return str(value)
  return '%.2f' % value

def is_number(value):
  return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_bench_output(text):
  """Parse the output of a benchmark program, a JSON object that
  bench-skeleton.c prints without its enclosing braces."""
  text = text.strip()
  if not text:
    raise ValueError('empty output')
  if text.startswith('"'):
    text = '{' + text + '}'
  text = re.sub(r',\s*([}\]])', r'\1', text)
  return json.loads(text)

def better(field, a, b):
  if not (is_number(a) and is_number(b)):
    return a
  if field in HIGHER_IS_BETTER:
    return max(a, b)
  return min(a, b)

def merge_best(best, current):
  """Fold the measurements of a run into the best ones so far."""
  for key, value in current.items():
    if isinstance(value, dict):
      merge_best(best.setdefault(key, {}), value)
    elif key in best:
      best[key] = better(key, best[key], value)
    else:
      best[key] = value


class BuildTree:
  """The glibc build tree the benchmarks are looked up in and run with."""

  def __init__(self, path):
    self.path = os.path.abspath(path)
    self.name = os.path.basename(self.path)
    if not os.path.isfile(self.file('config.make')):
      raise Error("'%s' is not a glibc build tree (no config.make)" % path)
    self.hardcoded_path = self._config_flag('build-hardcoded-path-in-tests')

  def file(self, *parts):
    return os.path.join(self.path, *parts)

  def _config_flag(self, name):
    with open(self.file('config.make')) as f:
      for line in f:
        key, sep, value = line.partition('=')
        if sep and key.strip() == name:
          return value.strip() == 'yes'
    return False

  def resolve(self, program):
    """The path of a benchmark of the tree ("exp", "bench-exp"), or of a
    program given by its path."""
    if os.path.dirname(program) or os.path.isfile(program):
      return program
    for candidate in ('bench-' + program, program):
      path = self.file('benchtests', candidate)
      if os.path.isfile(path):
        return path
    raise Error("no benchmark '%s' in %s (run glibc-tools.py bench-build?)"
                % (program, self.file('benchtests')))

  def rtld_prefix(self):
    """The test-via-rtld-prefix of the makefiles, if the tree needs it."""
    if self.hardcoded_path:
      return []
    library_path = ':'.join([self.path] + [self.file(d) for d in RPATH_DIRS])
    return [self.file('elf', 'ld.so'), '--library-path', library_path]

  def timing_type(self):
    program = self.file('benchtests', 'bench-timing-type')
    if not os.path.isfile(program):
      return None
    try:
      result = subprocess.run(self.rtld_prefix() + [program],
                              stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL,
                              universal_newlines=True)
    except OSError:
      return None
    return result.stdout.strip() if result.returncode == 0 else None


class Benchmark:
  """A benchmark command and the best measurements of its runs."""

  def __init__(self, name, command):
    self.name = name
    self.command = command
    self.results = None
    self.status = 'run'
    self.error = ''
    self.elapsed = 0.0

  def run_once(self):
    """Run the benchmark once; returns pass, fail or skip."""
    try:
      result = subprocess.run(self.command,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE,
                              universal_newlines=True)
    except OSError as exc:
      self.error = str(exc)
      return 'fail'
    if result.returncode == UNSUPPORTED:
      self.error = result.stderr.strip()
      return 'skip'
    if result.returncode != 0:
      self.error = 'exit status %d\n%s' % (result.returncode,
                                           result.stderr.strip())
      return 'fail'
    try:
      output = parse_bench_output(result.stdout)
    except ValueError as exc:
      self.error = 'unparsable output (%s):\n%s' % (exc, result.stdout.strip())
      return 'fail'
    if self.results is None:
      self.results = {}
    merge_best(self.results, output)
    return 'pass'

def bench_name(program, args):
  name = os.path.basename(program)
  if name.startswith('bench-'):
    name = name[len('bench-'):]
  return ' '.join([name] + args)

def make_benchmarks(specs, tree):
  benchmarks = []
  names = set()
  for spec in specs:
    words = shlex.split(spec)
    if not words:
      raise Error('empty benchmark command')
    program, args = words[0], words[1:]
    command = [program] + args
    if tree:
      program = tree.resolve(program)
      command = tree.rtld_prefix() + [program] + args
    name = bench_name(program, args)
    if name in names:
      raise Error("benchmark '%s' given twice" % name)
    names.add(name)
    benchmarks.append(Benchmark(name, command))
  return benchmarks


class Progress:
  """Live one-line-per-benchmark display, as in glibc-dev.py:

    <benchmark>:      | run <i>/<n> | <results|FAIL|SKIP> | <time>

  Redrawn in place on a terminal, printed once per benchmark otherwise.
  """

  # status -> (label, color); a pass shows the results instead.
  _STATUS = {
    'run': ('', ''),
    'pass': ('', bcolors.OKGREEN),
    'fail': ('FAIL', bcolors.FAIL),
    'skip': ('SKIP', bcolors.WARNING),
  }

  def __init__(self, names, nruns, out):
    self.out = out
    self.order = list(names)
    self.nruns = nruns
    self.namew = max(len(name) for name in names) + 1
    self.stepw = len(self._step(nruns))
    self.state = {name: ('', 'run', '', None) for name in names}
    self.began = {}

    rows = shutil.get_terminal_size((0, 0)).lines
    self.live = out.isatty() and 0 < len(self.order) < rows
    if self.live:
      out.write(''.join(self._line(name) + '\n' for name in self.order))
      out.flush()

  def _step(self, run):
    return 'run %d/%d' % (run, self.nruns)

  def _line(self, name):
    step, status, results, elapsed = self.state[name]
    label, color = self._STATUS[status]
    label = label or results
    return '%s | %s | %s | %s' % (
      colorize('%-*s' % (self.namew, name + ':'), bcolors.BOLD),
      colorize('%-*s' % (self.stepw, step), bcolors.WARNING),
      colorize('%-4s' % label, color) if color else '%-4s' % label,
      format_duration(elapsed) if elapsed is not None else '')

  def _redraw(self):
    self.out.write('\033[%dA' % len(self.order))
    for name in self.order:
      self.out.write('\r\033[K' + self._line(name) + '\n')
    self.out.flush()

  def running(self, name, run, results=''):
    self.began.setdefault(name, time.monotonic())
    self.state[name] = (self._step(run), 'run', results, None)
    if self.live:
      self._redraw()

  def finished(self, name, run, status, results=''):
    elapsed = time.monotonic() - self.began.get(name, time.monotonic())
    self.state[name] = (self._step(run), status, results, elapsed)
    if self.live:
      self._redraw()
    else:
      self.out.write(self._line(name) + '\n')
      self.out.flush()


def summarize(results):
  """The reciprocal-throughput/latency of the workload variants, or the
  mean of every variant without one, on one line."""
  if not results:
    return ''
  workloads, means = [], []
  for function in results.values():
    for variant, measurements in variants_of(function):
      name = variant or BASE_VARIANT
      rthroughput = measurements.get('reciprocal-throughput')
      latency = measurements.get('latency')
      if is_number(rthroughput) or is_number(latency):
        workloads.append('%s %s/%s' % (name, format_number(rthroughput),
                                       format_number(latency)))
      elif is_number(measurements.get('mean')):
        means.append('%s %s' % (name, format_number(measurements['mean'])))
  parts = workloads or means
  return ', '.join(parts) if parts else 'PASS'

def run_benchmarks(benchmarks, nruns, out):
  progress = Progress([b.name for b in benchmarks], nruns, out)
  for bench in benchmarks:
    began = time.monotonic()
    run = 0
    for run in range(1, nruns + 1):
      progress.running(bench.name, run, summarize(bench.results))
      status = bench.run_once()
      if status != 'pass':
        break
    bench.status = status
    bench.elapsed = time.monotonic() - began
    progress.finished(bench.name, run, status, summarize(bench.results))

def variants_of(function):
  return [(name, fields) for name, fields in function.items()
          if isinstance(fields, dict)]

def table_fields(variants):
  fields = set()
  for _, measurements in variants:
    fields.update(key for key, value in measurements.items()
                  if is_number(value) and key not in HIDDEN_FIELDS)
  order = {name: i for i, name in enumerate(FIELD_ORDER)}
  return sorted(fields, key=lambda f: (order.get(f, len(order)), f))

ANSI_ESCAPE = re.compile(r'\033\[[0-9;]*m')

def visible_len(text):
  return len(ANSI_ESCAPE.sub('', text))

def print_table(rows, header):
  """Print the rows under the header, the first column left aligned and
  the others right aligned, the color escapes not counting."""
  widths = [max(visible_len(row[i]) for row in [header] + rows)
            for i in range(len(header))]
  def pad(width, cell):
    return ' ' * (width - visible_len(cell))
  def fmt(row):
    cells = [row[0] + pad(widths[0], row[0])]
    cells += [pad(w, cell) + cell for w, cell in zip(widths[1:], row[1:])]
    return '  '.join(cells).rstrip()
  print(colorize(fmt(header), bcolors.BOLD))
  for row in rows:
    print(fmt(row))

def print_results(function, name):
  variants = variants_of(function)
  fields = table_fields(variants)
  if not variants or not fields:
    # The string and malloc benchmarks have a layout of their own.
    print('%s: %d entries, see -o for the results' % (name, len(function)))
    return
  rows = []
  for variant, measurements in variants:
    row = [variant or BASE_VARIANT]
    row += [format_number(measurements[f]) if f in measurements else '-'
            for f in fields]
    rows.append(row)
  print_table(rows, [name] + fields)

def print_report(benchmarks, verbose):
  """The errors of the benchmarks that failed and, with verbose, the
  measurements of every variant of the others."""
  for bench in benchmarks:
    if bench.status != 'pass':
      label = 'unsupported' if bench.status == 'skip' else 'failed'
      print(colorize('\n%s: %s' % (bench.name, label), bcolors.FAIL))
      for line in bench.error.splitlines():
        print('  ' + line)
    elif verbose:
      for name, function in bench.results.items():
        print()
        print_results(function, name)

def save_results(path, benchmarks, timing_type):
  """Write the results in the layout of the bench.out of "make bench"."""
  functions = {}
  for bench in benchmarks:
    if bench.results:
      functions.update(bench.results)
  document = {'timing_type': timing_type or 'unknown', 'functions': functions}
  with open(path, 'w') as f:
    json.dump(document, f, indent=2)
    f.write('\n')

def temporary_results(tree):
  fd, path = tempfile.mkstemp(prefix='glibc-bench-%s-' % tree.name,
                              suffix='.json')
  os.close(fd)
  return path

def command_run(opts):
  """Run the benchmarks in each build tree in turn and, with pairs of
  trees, compare the results of the first of each pair to those of the
  second."""
  trees = [BuildTree(path) for path in opts.trees] or [None]
  compare = len(trees) > 1
  # Look up the benchmarks in every tree before running any.
  runs = [(tree, make_benchmarks(opts.benchmarks, tree)) for tree in trees]
  outputs = opts.output or [None] * len(trees)
  nruns = opts.nruns
  nfail = 0
  saved = []
  for i, ((tree, benchmarks), output) in enumerate(zip(runs, outputs)):
    if i:
      print()
    print('running %d benchmark%s %d time%s each%s'
          % (len(benchmarks), 's' if len(benchmarks) != 1 else '',
             nruns, 's' if nruns != 1 else '',
             ' from %s' % tree.name if tree else ''))
    run_benchmarks(benchmarks, nruns, sys.stdout)
    # With pairs of trees, -v is for the comparison.
    print_report(benchmarks, opts.verbose and not compare)
    nfail += sum(1 for b in benchmarks if b.status == 'fail')
    if not any(b.status == 'pass' for b in benchmarks):
      output = None
    elif compare and not output:
      output = temporary_results(tree)
    if output:
      save_results(output, benchmarks, tree.timing_type() if tree else None)
      print('\nresults: %s' % output)
    saved.append(output)
  if not compare:
    return 1 if nfail else 0

  labels = opts.table_labels or [None] * (len(trees) // 2)
  pairs, skipped = [], []
  for i in range(0, len(trees), 2):
    old, new = saved[i], saved[i + 1]
    if old and new:
      pairs.append((labels[i // 2], old, new))
    else:
      skipped.append((trees[i].name, trees[i + 1].name))
  if pairs:
    print()
  if pairs and opts.table_labels:
    print_tables([(label, load_results(old)[0], load_results(new)[0])
                  for label, old, new in pairs], opts.functions)
  else:
    for i, (_, old, new) in enumerate(pairs):
      if i:
        print()
      compare_files(old, new, opts)
  for old, new in skipped:
    print(colorize('\nnothing to compare between %s and %s: no benchmark '
                   'passed in one of them' % (old, new), bcolors.FAIL))
  return 1 if nfail or skipped else 0


def load_results(path):
  """The functions and timing type of a results file."""
  try:
    with open(path) as f:
      document = json.load(f)
  except (OSError, ValueError) as exc:
    raise Error("cannot read '%s': %s" % (path, exc))
  if not isinstance(document, dict):
    raise Error("'%s' does not hold benchmark results" % path)
  if 'functions' in document:
    return document['functions'], document.get('timing_type', 'unknown')
  return document, 'unknown'

def flatten(value, path=()):
  """The numbers of a results tree as (path, value), lists indexed."""
  if isinstance(value, dict):
    items = [(k, v) for k, v in value.items() if k not in HIDDEN_FIELDS]
  elif isinstance(value, list):
    items = enumerate(value)
  else:
    if is_number(value):
      yield path, value
    return
  for key, item in items:
    for entry in flatten(item, path + (str(key),)):
      yield entry

def describe(path):
  """The (function, variant, field, field[index]) of a flattened path."""
  end = len(path) - 1
  while end > 1 and path[end].isdigit():
    end -= 1
  field = path[end]
  name = field + ''.join('[%s]' % i for i in path[end + 1:])
  return path[0], '/'.join(path[1:end]) or BASE_VARIANT, field, name

def change_of(field, old, new):
  """The percent change and whether it is an improvement."""
  if old == 0:
    return None, None
  percent = (new - old) * 100.0 / old
  improved = percent > 0 if field in HIGHER_IS_BETTER else percent < 0
  return percent, improved

def geomean_change(ratios):
  """The geometric mean of new/old ratios as a percent change."""
  if not ratios:
    return None
  return (math.exp(sum(math.log(r) for r in ratios) / len(ratios)) - 1) * 100

def compare_results(old, new, threshold, verbose):
  """With verbose, print the measurements side by side.  Returns how many
  improved and regressed beyond the threshold and the new/old ratios of
  each function, those of the higher-is-better measurements inverted."""
  olds = dict(flatten(old))
  news = dict(flatten(new))
  paths = list(olds)
  paths += [path for path in news if path not in olds]
  rows = []
  nbetter = nworse = 0
  ratios = {}
  for path in paths:
    a, b = olds.get(path), news.get(path)
    function, variant, field, name = describe(path)
    row = [function, variant, name,
           format_number(a) if a is not None else '-',
           format_number(b) if b is not None else '-']
    if a is None or b is None:
      row.append('')
    else:
      percent, improved = change_of(field, a, b)
      if percent is None or a <= 0 or b <= 0:
        row.append('')
      else:
        ratio = b / a if field not in HIGHER_IS_BETTER else a / b
        ratios.setdefault(function, []).append(ratio)
        cell = '%+.2f%%' % percent
        if abs(percent) >= threshold:
          if improved:
            nbetter += 1
            cell = colorize(cell, bcolors.OKGREEN)
          else:
            nworse += 1
            cell = colorize(cell, bcolors.FAIL)
        row.append(cell)
    rows.append(row)
  if verbose:
    print_table(rows, ['function', 'variant', 'measurement', 'old', 'new',
                       'change'])
    print()
  return nbetter, nworse, ratios

def print_geomeans(ratios, threshold):
  """The geomean of the change of each function as a table."""
  rows = []
  for function, function_ratios in ratios.items():
    percent = geomean_change(function_ratios)
    cell = '%+.2f%%' % percent
    if abs(percent) >= threshold:
      cell = colorize(cell, bcolors.OKGREEN if percent < 0 else bcolors.FAIL)
    rows.append([function, cell])
  print_table(rows, ['function', 'geomean'])

def compare_files(oldpath, newpath, opts):
  old, old_timing = load_results(oldpath)
  new, new_timing = load_results(newpath)
  if old_timing != new_timing:
    print(colorize('warning: timing types differ: %s (%s) vs %s (%s)'
                   % (old_timing, oldpath, new_timing, newpath),
                   bcolors.WARNING))
  print('old: %s\nnew: %s\n' % (oldpath, newpath))
  nbetter, nworse, ratios = compare_results(old, new, opts.threshold,
                                            opts.verbose)
  if ratios:
    print_geomeans(ratios, opts.threshold)
    print()
  overall = geomean_change([r for rs in ratios.values() for r in rs])
  summary = 'summary: %d improvements, %d regressions beyond %g%%' \
            % (nbetter, nworse, opts.threshold)
  if overall is not None:
    summary += ', geomean %+.2f%% (lower is better)' % overall
  print(colorize(summary, bcolors.FAIL if nworse else bcolors.OKGREEN))

def command_compare(opts):
  oldpath, newpath = opts.compare
  compare_files(oldpath, newpath, opts)
  return 0


TABLE_FIELDS = ('latency', 'reciprocal-throughput')

def print_tables(pairs, selected):
  """One table per function, measurement and workload, a row per
  (label, old, new) pair; only the selected functions if given."""
  functions = []
  for _, _, new in pairs:
    functions += [f for f in new if f not in functions]
  if selected:
    missing = [f for f in selected if f not in functions]
    if missing:
      raise Error("no function '%s' in the results (they have: %s)"
                  % (missing[0], ', '.join(functions)))
    functions = [f for f in functions if f in selected]
  width = max(len(label) for label, _, _ in pairs) + 2
  first = True
  for function in functions:
    workloads = []
    for _, _, new in pairs:
      workloads += [w for w in new.get(function, {})
                    if isinstance(new[function][w], dict)
                    and w not in workloads]
    if not workloads:
      continue
    fields = [f for f in TABLE_FIELDS
              if any(f in new.get(function, {}).get(w, {})
                     for _, _, new in pairs for w in workloads)]
    if not first:
      print()
    first = False
    if len(functions) > 1:
      print('%s:' % function)
    for field in fields:
      print('* %s' % field)
      for workload in workloads:
        if not any(field in new.get(function, {}).get(workload, {})
                   for _, _, new in pairs):
          continue
        name = workload[len('workload-'):] if workload.startswith('workload-') else workload
        print('- input: %s' % name)
        print('%-*s%12s%14s%14s' % (width, '', 'master', 'patched', 'improvement'))
        for label, old, new in pairs:
          a = old.get(function, {}).get(workload, {}).get(field)
          b = new.get(function, {}).get(workload, {}).get(field)
          if not (is_number(a) and is_number(b)) or a <= 0 or b <= 0:
            print('%-*s%12s%14s%14s' % (width, label, '-', '-', '-'))
            continue
          ratio = b / a if field in HIGHER_IS_BETTER else a / b
          print('%-*s%12.4f%14.4f%13.2f%%' % (width, label, a, b, (ratio - 1) * 100))
        print()

def command_table(opts):
  pairs = []
  for spec in opts.table:
    # The label ends at the first '=' or ':'.
    parts = re.split(r'[=:]', spec, maxsplit=2)
    if len(parts) != 3 or not all(parts):
      raise Error("expected LABEL=OLD:NEW, got '%s'" % spec)
    label, old, new = parts
    pairs.append((label, load_results(old)[0], load_results(new)[0]))
  print_tables(pairs, opts.functions)
  return 0

def positive_int(string):
  try:
    value = int(string)
  except ValueError:
    value = 0
  if value < 1:
    raise argparse.ArgumentTypeError('expected a positive number')
  return value

def get_parser():
  parser = argparse.ArgumentParser(
    description=__doc__ % {'prog': os.path.basename(sys.argv[0])},
    formatter_class=argparse.RawDescriptionHelpFormatter,
    usage='%(prog)s [-n N] [-C TREE] [-v] [-o FILE] BENCH [BENCH ...]\n'
          '       %(prog)s -C OLD -C NEW [-T LABEL] '
          '[-C OLD -C NEW [-T LABEL] ...] [-n N]\n'
          '                [-o FILE ...] [-t PERCENT] [-v] [-f FUNCTION] '
          'BENCH [BENCH ...]\n'
          '       %(prog)s --compare OLD NEW [-t PERCENT] [-v]\n'
          '       %(prog)s --table LABEL=OLD:NEW [LABEL=OLD:NEW ...] '
          '[-f FUNCTION]')
  parser.add_argument('benchmarks', metavar='BENCH', nargs='*',
                      help='benchmark command: a program and its arguments '
                           '(quote them together), or with -C the name of '
                           'a benchmark of the build tree, such as "exp" '
                           'or "bench-memcpy"')
  parser.add_argument('-n', dest='nruns', metavar='N', type=positive_int,
                      default=5,
                      help='run each benchmark N times and keep the best '
                           'of every measurement (default: %(default)s)')
  parser.add_argument('-C', dest='trees', metavar='TREE', action='append',
                      default=[],
                      help='glibc build tree to take the benchmarks from '
                           'and run them with; given for pairs of trees, '
                           'before and after a change, run them in each '
                           'tree in turn and compare the results of each '
                           'pair')
  parser.add_argument('-v', dest='verbose', action='store_true',
                      help='also print every measurement of each benchmark '
                           'variant, after the run or in the comparison')
  parser.add_argument('-o', dest='output', metavar='FILE', action='append',
                      help='save the results to FILE as JSON, in the layout '
                           'of the bench.out of "make bench", for --compare; '
                           'with pairs of -C, give it once per tree, '
                           'otherwise the results go to temporary files')
  parser.add_argument('--compare', metavar=('OLD', 'NEW'), nargs=2,
                      help='instead of running anything, compare the results '
                           'saved by -o in OLD and NEW')
  parser.add_argument('--table', metavar='LABEL=OLD:NEW', nargs='+',
                      help='instead of running anything, print the results '
                           'saved by -o in OLD and NEW as commit message '
                           'tables, one row per LABEL (LABEL:OLD:NEW is '
                           'accepted too)')
  parser.add_argument('-T', dest='table_labels', metavar='LABEL',
                      action='append',
                      help='with pairs of -C, print the results as --table '
                           'does instead of comparing them, a row per pair; '
                           'give it once per pair, the first LABEL naming '
                           'the first pair')
  parser.add_argument('-f', dest='functions', metavar='FUNCTION',
                      action='append',
                      help='with --table or -T, only print the tables of '
                           'FUNCTION; may be given several times')
  parser.add_argument('-t', dest='threshold', metavar='PERCENT', type=float,
                      default=5.0,
                      help='with --compare or pairs of -C, the change beyond '
                           'which a measurement counts as an improvement '
                           'or a regression (default: %(default)s)')
  return parser

def main(argv):
  parser = get_parser()
  opts = parser.parse_args(argv)
  if (opts.compare or opts.table) and opts.benchmarks:
    parser.error('--compare and --table take no benchmarks')
  if opts.compare and opts.table:
    parser.error('--compare and --table are exclusive')
  if opts.functions and not (opts.table or opts.table_labels):
    parser.error('-f needs --table or -T')
  if not opts.compare and not opts.table and not opts.benchmarks:
    parser.error('no benchmark given')
  ntrees = len(opts.trees)
  if ntrees > 1 and ntrees % 2:
    parser.error('-C must be given once, or twice per pair of trees')
  if opts.table_labels and len(opts.table_labels) != ntrees // 2:
    parser.error('-T must be given once per pair of -C')
  if opts.output and len(opts.output) != max(1, ntrees):
    parser.error('-o must be given once per -C' if ntrees > 1
                 else '-o may be given only once')

  global USE_COLOR
  USE_COLOR = sys.stdout.isatty() and not os.environ.get('NO_COLOR')

  try:
    if opts.compare:
      return command_compare(opts)
    if opts.table:
      return command_table(opts)
    return command_run(opts)
  except Error as exc:
    print('error: %s' % exc, file=sys.stderr)
    return 2
  except KeyboardInterrupt:
    print()
    return 130

if __name__ == '__main__':
  sys.exit(main(sys.argv[1:]))
