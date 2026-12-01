#! /usr/bin/env python3

import sys
import os
import re
import fnmatch
import glob
import copy
import shutil
import argparse
import subprocess
import math
import time
import platform
import configparser
import collections
import concurrent.futures
import threading

from glibc_abis import SPECIAL_LISTS

"""
glibc-tools.py is a script that configures, builds, and checks multiple
glibc builds using different compilers targeting different architectures.
"""

PATHS = {}

SUFFIX = ""

# The [clang] section of ~/.glibc-tools.ini, VERSION -> install prefix, in
# the order glibc-tools-config.py --clang set them: the last one is what a
# bare --clang uses.
CLANG = {}

ACTIONS = (
  'configure',
  'copylibs',
  'make',
  'check',
  'check-parallel',
  'check-abi',
  'update-abi',
  'bench-build',
  'update-syscall-lists',
  'list',
  'cleanup')

def read_config(srcdir, suffix):
  config = configparser.RawConfigParser()
  # The clang versions are kept as spelled.
  config.optionxform = str
  cfgpath = os.path.expanduser("~/.glibc-tools.ini")
  config.read(cfgpath)
  if 'glibc-tools' not in config.sections() \
     or 'srcdir' not in config['glibc-tools'] \
     or 'builddir' not in config['glibc-tools'] \
     or 'logsdir' not in config['glibc-tools'] \
     or 'compilers' not in config['glibc-tools']:
    print("error: config invalid, run glibc-tools-config.py")
    sys.exit(1)
  global PATHS, SUFFIX
  PATHS = dict(config['glibc-tools'])
  if 'clang' in config.sections():
    CLANG.update(config['clang'])
  if srcdir:
    PATHS['srcdir'] = os.path.join (
      os.path.dirname(os.path.normpath(PATHS['srcdir'])), srcdir)
  if suffix:
    SUFFIX = '-' + suffix

# A trailing -gcc<version> on an ABI name selects a specific gcc version for
# that ABI (with the same meaning as the global --gccversion option): the
# compiler is looked up under "<compilers>/<version>/..." and the build
# directory and display name carry a "-gcc<version>" tag.  ABI names never
# contain "-gcc" otherwise, so splitting on the last occurrence is safe.
GCCVERSION_RE = re.compile(r'^(?P<base>.+)-gcc(?P<version>.+)$')

def split_gccversion(name, default):
  m = GCCVERSION_RE.match(name)
  if m:
    return m.group('base'), m.group('version')
  return name, default

def gccversion_tag(gccversion):
  return '-gcc' + gccversion if gccversion else ''

def canonical_name(base_name, gccversion):
  return base_name + gccversion_tag(gccversion)

def expand_configs(tokens):
  """Expand the requested config tokens, resolving SPECIAL_LISTS names.

  A -gcc<version> tag on a special-list name (e.g. "sparc-gcc12") is applied
  to every member of the list, so "sparc-gcc12" builds the whole sparc list
  with gcc 12.  Individual ABI names are passed through unchanged (their tag,
  if any, is handled later during resolution)."""
  result = []
  for token in tokens:
    base, gccversion = split_gccversion(token, '')
    members = SPECIAL_LISTS.get(base)
    if members is None:
      result.append(token)
    else:
      result.extend(canonical_name(m, gccversion) for m in members)
  return result

def match_configs(patterns, known):
  known = sorted(known)
  result = []
  errors = []
  for pattern in patterns:
    base, gccversion = split_gccversion(pattern, '')
    matches = fnmatch.filter(known, base)
    if not matches:
      errors.append("error: no configuration matches '%s'" % pattern)
      continue
    result.extend(canonical_name(m, gccversion) for m in matches)
  return result, errors

def remove_dirs(*args):
  """Remove directories and their contents if they exist."""
  for dir in args:
    shutil.rmtree(dir, ignore_errors=True)

def remove_recreate_dirs(*args):
  """Remove directories if they exist, and create them as empty."""
  remove_dirs(*args)
  for dir in args:
    os.makedirs(dir, exist_ok=True)

def create_file(filename):
  os.makedirs(os.path.dirname(filename), exist_ok=True)
  return open(filename, "w")

def build_dir(abi):
  # abi is the canonical name, so it already carries any -gcc<version> tag.
  return PATHS['builddir'] + '/' + abi + SUFFIX

PLATFORM_MAP = { "ppc64le" : "powerpc64le" }

def build_triplet():
  platstr = platform.machine()
  if platstr in PLATFORM_MAP:
    platstr = PLATFORM_MAP[platstr]
  return platstr + "-linux-gnu"

def system_tool(compiler, tool):
  """Return the program of the --system-gcc toolchain for a compiler.

  It is looked up in PATH as <arch>-<os>-<tool>, the name the distribution
  cross toolchains install (aarch64-linux-gnu-gcc), and for the compiler of
  the build machine itself also as the plain tool name, since the native
  toolchain may not provide the prefixed one.  The prefixed name is returned
  when nothing is found, so a missing toolchain is reported by the name that
  was looked for.
  """
  prefix = '%s-%s' % (compiler.arch, compiler.os)
  names = ['%s-%s' % (prefix, tool)]
  if prefix == build_triplet():
    names.append(tool)
  for name in names:
    path = shutil.which(name)
    if path:
      return path
  return names[0]

class Config:
  """A configuration for building a compiler and associated libraries."""

  def __init__(self, ctx, arch, os_name, variant=None, glibcs=None,
               extra_glibcs=None):
    """Initialize a Config object."""
    self.ctx = ctx
    self.arch = arch
    self.os = os_name
    self.variant = variant
    if variant is None:
      self.name = '%s-%s' % (arch, os_name)
    else:
      self.name = '%s-%s-%s' % (arch, os_name, variant)
    self.triplet = '%s-glibc-%s' % (arch, os_name)
    if glibcs is None:
      glibcs = [{'variant': variant}]
    if extra_glibcs is None:
      extra_glibcs = []
    glibcs = [Glibc(self, **g) for g in glibcs]
    extra_glibcs = [Glibc(self, **g) for g in extra_glibcs]
    self.all_glibcs = glibcs + extra_glibcs
    self.glibcs = glibcs


class bcolors:
  HEADER = '\033[95m'
  OKBLUE = '\033[94m'
  OKCYAN = '\033[36m'
  OKGREEN = '\033[92m'
  WARNING = '\033[93m'
  FAIL = '\033[91m'
  ENDC = '\033[0m'
  BOLD = '\033[1m'
  UNDERLINE = '\033[4m'

def format_duration(seconds):
  """Format a wall-clock duration as a compact HhMmSs string."""
  seconds = int(round(seconds))
  h, rem = divmod(seconds, 3600)
  m, s = divmod(rem, 60)
  if h:
    return '%dh%02dm%02ds' % (h, m, s)
  if m:
    return '%dm%02ds' % (m, s)
  return '%ds' % s

def format_size(nbytes):
  """Format a byte count as a compact human-readable string."""
  for unit in ('B', 'KiB', 'MiB'):
    if nbytes < 1024:
      return '%d%s' % (nbytes, unit)
    nbytes /= 1024.0
  return '%.1fGiB' % nbytes

def format_percent(cpu, wall):
  """Format CPU seconds as a percentage of a wall-clock duration.

  100% is one core kept busy for the whole duration, so a parallel make shows
  roughly 100% times the number of cores it managed to keep working.
  """
  if wall <= 0:
    return '-'
  return '%d%%' % round(100.0 * cpu / wall)

def print_summary(steps, usages, total_elapsed, peak_rss, resources):
  """Print a per-step, per-ABI and total time and resource usage summary.

  usages maps each ABI display name to a {step: Usage} dict.  A row's step
  columns and its total are wall-clock times, the total being the sum of the
  steps since the steps of an ABI run serially; total_elapsed is instead the
  wall-clock time of the whole invocation, and as ABIs run concurrently it is
  typically far less than the sum of the rows.

  Without resources (-r) that is all that is printed.  With it each row also
  gets a cpu column, the CPU time the ABI's build commands used, and a %cpu
  one, that against the ABI's own wall-clock total, which is the average
  number of cores the build kept busy; the maxrss column is the largest
  single process seen in the build (see run_cmd), while peak_rss is the peak
  memory of the whole invocation with all its concurrent builds together.
  """
  cols = list(steps) + ['total']
  if resources:
    cols += ['|', 'cpu', '%cpu', 'maxrss']
  rows = []
  total_cpu = 0.0
  for name in sorted(usages):
    used = usages[name]
    # An ABI aborted before it ran a single step has nothing to report.
    if not used:
      continue
    wall = sum(u.wall for u in used.values())
    cells = [format_duration(used[s].wall) if s in used else '-' for s in steps]
    cells.append(format_duration(wall))
    if resources:
      cpu = sum(u.cpu for u in used.values())
      total_cpu += cpu
      cells.extend(['|', format_duration(cpu), format_percent(cpu, wall),
                    format_size(max(u.rss for u in used.values()))])
    rows.append((name, cells))
  if not rows:
    return
  namew = max(len(n) for n, _ in rows)
  colw = [max(len(cols[i]), max(len(cells[i]) for _, cells in rows))
          for i in range(len(cols))]

  def fmt_row(name_field, cells):
    return name_field + '  ' + '  '.join('%*s' % (colw[i], cells[i])
                                         for i in range(len(cols)))

  print(bcolors.BOLD + ('Summary:' if resources else 'Timings:') + bcolors.ENDC)
  print(fmt_row(' ' * namew, cols))
  for name, cells in rows:
    name_field = bcolors.BOLD + bcolors.OKCYAN + ('%-*s' % (namew, name)) \
                 + bcolors.ENDC
    print(fmt_row(name_field, cells))

  totals = ['%stotal:%s %s' % (bcolors.BOLD, bcolors.ENDC,
                               format_duration(total_elapsed))]
  if total_cpu:
    totals.append('cpu %s' % format_duration(total_cpu))
    totals.append('%s of %d cores'
                  % (format_percent(total_cpu, total_elapsed),
                     available_cpus()))
  if peak_rss:
    totals.append('peak rss %s' % format_size(peak_rss))
  print('  '.join(totals))

class Reporter:
  """Live one-line-per-ABI progress display.

  Every ABI owns a fixed line, listed in alphabetical order and updated in
  place as the ABI advances through its build steps:

    <abi>:            | <current action> | <PASS|FAIL> | <time> [<%cpu> <maxrss>]

  The ABI name is shown in bold cyan and the action in yellow; the action
  column tracks the step being run, the status column is empty while the
  step is in progress and shows the step's result once it finishes (in blue
  for a success, red for a failure, and cyan for a step -k skipped as already
  done), and the time column shows how long
  the finished step took, followed by the CPU and the memory it used when
  resources (-r) is set.

  When the output is not a terminal (or has more ABIs than fit on it), the
  in-place redraw is dropped and the line is printed whenever a step
  finishes instead.
  """

  _ABI_COLOR = bcolors.BOLD + bcolors.OKCYAN
  _ACT_COLOR = bcolors.WARNING

  # status -> (label, color)
  _STATUS = {
    'run':  ('', ''),
    'pass': ('PASS', bcolors.OKBLUE),
    'fail': ('FAIL', bcolors.FAIL),
    'skip': ('SKIP', bcolors.OKCYAN),
  }

  def __init__(self, entries, steps, resources):
    # entries: list of (abi, display name); steps: ordered step names;
    # resources: whether to report the CPU and memory of each step.
    self.order = sorted((name for _, name in entries))
    self.abi_name = dict(entries)
    self.resources = resources
    self.namew = max((len(n) for n in self.order), default=0) + 1
    self.actw = max((len(s) for s in steps), default=0)
    self.state = {name: ('', 'run', None) for name in self.order}
    self.lock = threading.Lock()

    rows = shutil.get_terminal_size((0, 0)).lines
    self.live = sys.stdout.isatty() and 0 < len(self.order) < rows
    if self.live:
      sys.stdout.write(''.join(self._line(n) + '\n' for n in self.order))
      sys.stdout.flush()

  @staticmethod
  def _paint(text, color):
    return color + text + bcolors.ENDC if color else text

  def _line(self, name):
    action, status, usage = self.state[name]
    label, scolor = self._STATUS[status]
    abi = self._paint('%-*s' % (self.namew, name + ':'), self._ABI_COLOR)
    act = self._paint('%-*s' % (self.actw, action), self._ACT_COLOR)
    stat = self._paint('%-4s' % label, scolor)
    if usage is None:
      ustr = ''
    elif self.resources:
      ustr = '%8s %5s %s' % (format_duration(usage.wall),
                             format_percent(usage.cpu, usage.wall),
                             format_size(usage.rss))
    else:
      ustr = format_duration(usage.wall)
    return '%s | %s | %s | %s' % (abi, act, stat, ustr)

  def _redraw(self):
    # Move to the top of the block and rewrite every line in place.
    sys.stdout.write('\033[%dA' % len(self.order))
    for name in self.order:
      sys.stdout.write('\r\033[K' + self._line(name) + '\n')
    sys.stdout.flush()

  def running(self, abi, step):
    name = self.abi_name[abi]
    with self.lock:
      self.state[name] = (step, 'run', None)
      if self.live:
        self._redraw()

  def _settle(self, abi, step, status, usage):
    name = self.abi_name[abi]
    with self.lock:
      self.state[name] = (step, status, usage)
      if self.live:
        self._redraw()
      else:
        print(self._line(name))

  def finished(self, abi, step, ok, usage=None):
    self._settle(abi, step, 'pass' if ok else 'fail', usage)

  def skipped(self, abi, step):
    self._settle(abi, step, 'skip', None)

  def failed(self, abi, step='<exception>'):
    self.finished(abi, step, False)


def create_outfile(strtype, abi, action, suffix):
  filename = PATHS[strtype] + '/' + abi
  filename += SUFFIX
  return create_file(filename + '_' + action + suffix)

# What one build step cost: its wall-clock time and CPU time in seconds and
# its peak memory in bytes (see run_cmd for exactly which peak).
Usage = collections.namedtuple('Usage', 'wall cpu rss')

def run_cmd(abi, action, cmds, abort=None):
  """Run the commands of one build step in turn, returning the exit status of
  each and the resource usage of them all.

  Only a --test check has several, one make per test; they all run, so
  that every test gets a verdict, unless ABORT is set.

  The usage covers the commands and every process they spawned, so the make
  steps account for their compilers too.  Its rss is the kernel's ru_maxrss
  (which Linux reports in kilobytes), the high-water mark of the largest
  single process in the step rather than the sum of whatever ran concurrently:
  it says how big the fattest compiler grew, not how much memory the build
  held at once (MemorySampler measures that, for the invocation as a whole).
  """
  builddir = build_dir (abi)
  statuses = []
  wall = cpu = 0.0
  rss = 0
  with create_outfile('logsdir', abi, action, '.out') as outfile, \
       create_outfile('logsdir', abi, action, '.err') as errfile:
    for cmd in cmds:
      if abort is not None and abort.is_set():
        break
      start = time.monotonic()
      proc = subprocess.Popen(cmd, cwd=builddir, stdout=outfile,
                              stderr=errfile)
      # Reap the child here rather than through Popen.wait so that the kernel
      # hands back its resource usage; storing the status in the Popen keeps
      # it from later waiting for a child that no longer exists.
      _, status, ru = os.wait4(proc.pid, 0)
      wall += time.monotonic() - start
      proc.returncode = -os.WTERMSIG(status) if os.WIFSIGNALED(status) \
                        else os.WEXITSTATUS(status)
      statuses.append(proc.returncode)
      cpu += ru.ru_utime + ru.ru_stime
      rss = max(rss, ru.ru_maxrss * 1024)
  return statuses, Usage(wall, cpu, rss)

try:
  PAGE_SIZE = os.sysconf('SC_PAGE_SIZE')
except (AttributeError, ValueError, OSError):
  PAGE_SIZE = 4096

def tree_rss(root):
  """Sum the resident memory of a process and all of its descendants.

  Returns the total in bytes, or 0 if /proc is not available.
  """
  children = {}
  rss = {}
  try:
    entries = os.listdir('/proc')
  except OSError:
    return 0
  for entry in entries:
    if not entry.isdigit():
      continue
    try:
      with open('/proc/' + entry + '/stat', 'rb') as f:
        # Skip past the comm field: it is parenthesised and may itself contain
        # spaces, while every field after it has a fixed position.
        fields = f.read().rpartition(b')')[2].split()
      pid = int(entry)
      children.setdefault(int(fields[1]), []).append(pid)
      rss[pid] = int(fields[21]) * PAGE_SIZE
    except (OSError, IndexError, ValueError):
      # The process exited while being read, so it holds no memory anymore.
      continue
  total = 0
  pending = [root]
  while pending:
    pid = pending.pop()
    total += rss.get(pid, 0)
    pending.extend(children.get(pid, ()))
  return total

class MemorySampler(threading.Thread):
  """Background sampler for the peak memory of the whole invocation.

  The per-step ru_maxrss cannot be added up across steps or ABIs to tell how
  much memory a run really needed, both because it is a per-process peak and
  because concurrent builds reach their peaks at unrelated times.  This
  thread measures that directly instead, by periodically summing the resident
  memory of every descendant of this script; the result is the number that
  says whether a given -p spread fits in the machine.  A peak shorter than
  the sampling interval can be missed.
  """

  INTERVAL = 1.0

  def __init__(self):
    # A daemon thread so that a sampler still running cannot hold up an exit.
    threading.Thread.__init__(self, daemon=True)
    self.peak = 0
    self.done = threading.Event()

  def run(self):
    while not self.done.wait(self.INTERVAL):
      self.peak = max(self.peak, tree_rss(os.getpid()))

  def stop(self):
    """Stop sampling and return the peak seen, in bytes."""
    self.done.set()
    self.join()
    return self.peak

# Actions that run the test suite and leave a summary in tests.sum.
TEST_ACTIONS = ('check', 'check-parallel')

# Steps that -k may skip on a re-run: their work is a pure function of their
# command line, so a stamp recording the command of the last successful run
# tells whether running again would just redo the same work.  make and the
# check steps are never stamped: make is incremental on its own and must run
# to pick up source changes, and the checks are the work being requested.
STAMPED_ACTIONS = ('configure', 'copylibs')

def stamp_file(abi, action):
  # Kept inside the build directory so that a non--k run, which wipes the
  # directory, invalidates the stamps with it.
  return os.path.join(build_dir(abi), '.glibc-tools-stamps', action)

def stamp_content(cmd):
  return '\0'.join(cmd)

def read_stamp(abi, action):
  try:
    with open(stamp_file(abi, action)) as f:
      return f.read()
  except OSError:
    return None

def write_stamp(abi, action, cmd):
  path = stamp_file(abi, action)
  os.makedirs(os.path.dirname(path), exist_ok=True)
  with open(path, 'w') as f:
    f.write(stamp_content(cmd))

def stamp_valid(abi, action, cmd):
  """Whether a stamped step may be skipped: its last successful run used this
  exact command and its outputs are still in the build directory."""
  if read_stamp(abi, action) != stamp_content(cmd):
    return False
  builddir = build_dir(abi)
  if action == 'configure':
    return os.path.isfile(os.path.join(builddir, 'config.status'))
  if action == 'copylibs':
    # The command is cp <libs...> <builddir>.
    return all(os.path.isfile(os.path.join(builddir, os.path.basename(lib)))
               for lib in cmd[1:-1])
  return True

def failing_tests(abi, subdirs=()):
  # The failing tests of a test run are the 'FAIL:' lines of the test summary
  # left in the build directory, the whole-suite tests.sum, or each requested
  # subdirectory's own subdir-tests.sum for a --subdir run.
  builddir = build_dir (abi)
  if subdirs:
    sumfiles = [os.path.join(builddir, d, 'subdir-tests.sum') for d in subdirs]
  else:
    sumfiles = [os.path.join(builddir, 'tests.sum')]
  fails = []
  for sumfile in sumfiles:
    try:
      with open(sumfile) as f:
        fails.extend(line.rstrip('\n') for line in f if line.startswith('FAIL:'))
    except OSError:
      pass
  return fails

def failing_single_tests(abi, tests, statuses, ran):
  """The failures of a --test check, STATUSES being the exit status of the
  make of each test.  That make fails only when the test does not build;
  the verdict of a test that ran (RAN) is in its .test-result."""
  builddir = build_dir (abi)
  fails = []
  for test, status in zip(tests, statuses):
    if status:
      fails.append('BUILD-ERROR: %s' % test)
    elif ran:
      try:
        with open(os.path.join(builddir, test + '.test-result')) as f:
          fails.extend(line.rstrip('\n') for line in f
                       if line.startswith('FAIL:'))
      except OSError:
        fails.append('UNRESOLVED: %s' % test)
  return fails

def read_test_vars(builddir):
  """The srcdir of a build directory's Makefile, and the variables it passes
  to "make test": TEST_CC and TEST_CXX as CC and CXX, and each test-<name>
  as <name>.  A --test build passes them alike, to build the same program."""
  srcdir = PATHS['srcdir']
  variables = []
  with open(os.path.join(builddir, 'Makefile')) as f:
    for line in f:
      m = re.match(r'([A-Za-z][\w-]*)\s*=\s*(.*?)\s*$', line)
      if not m:
        continue
      name, value = m.groups()
      if name == 'srcdir':
        srcdir = value
      elif name in ('TEST_CC', 'TEST_CXX') or name.startswith('test-'):
        # "TEST_" and "test-" are both five characters long.
        variables.append('%s=%s' % (name[5:], value))
  return srcdir, variables


class Context:
  def __init__ (self, opts):
    self.parallelize = opts.parallelize[0]
    self.build_jobs = opts.parallelize[1]

    # Total make-job budget for the whole invocation.  current_jobs() hands
    # each build an even share of it based on how many builds are running, so
    # the make -j of a build grows into the cores freed as other builds
    # finish instead of staying pinned at build_jobs; with the pool full the
    # share is exactly build_jobs and the last build left running gets the
    # whole budget.
    self.budget = self.parallelize * self.build_jobs
    self.active = 0
    self.active_lock = threading.Lock()

    self.run_built_tests = 'yes' if opts.run_built_tests else 'no'

    self.subdirs = opts.subdirs
    self.tests = opts.tests

    self.timeoutfactor = opts.timeoutfactor

    self.extra_config_opts = []
    self.extra_config_opts.append("--enable-stack-protector={}".format(opts.enable_stackprot))
    if opts.disable_pie:
      self.extra_config_opts.append("--disable-default-pie")
    self.extra_config_opts.append("--enable-bind-now={}".format(opts.enable_bind_now))
    self.extra_config_opts.append("--enable-profile={}".format(opts.enable_profile))
    self.extra_config_opts.append("--enable-fortify-source={}".format(opts.enable_fortify))
    if not opts.enable_multiarch:
      self.extra_config_opts.append("--disable-multi-arch")
    if opts.disable_werror:
      self.extra_config_opts.append("--disable-werror")
    if opts.with_kernel:
      self.extra_config_opts.append("--enable-kernel={}".format(opts.with_kernel))
    if opts.hardcoded:
      self.extra_config_opts.append("--enable-hardcoded-path-in-tests")
    if opts.enable_sframe:
      self.extra_config_opts.append("--enable-sframe")
    if opts.cflags:
      self.extra_config_opts.append("CFLAGS={}".format(opts.cflags))
      self.extra_config_opts.append("CXXFLAGS={}".format(opts.cflags))

    if opts.test_cc:
      self.extra_config_opts.append("TEST_CC={}".format(opts.test_cc))
    if opts.test_cxx:
      self.extra_config_opts.append("TEST_CXX={}".format(opts.test_cxx))

    self.system_gcc = opts.system_gcc
    # (version, install prefix) of --clang, None to build with gcc.
    self.clang = (opts.clang, CLANG[opts.clang]) \
                 if opts.clang is not None else None
    # The linker of a --clang build: 'lld' or 'bfd'.
    self.clang_ld = opts.clang_ld
    # (clang install prefix, target) -> whether it defaults to the LLVM
    # runtimes, filled in by Glibc.clang_llvm_runtime.
    self.clang_llvm_runtime = {}

    self.keep = opts.keep
    self.status_log_list = []
    self.glibc_configs = {}
    self.configs = {}
    # Per-run map (canonical name -> Glibc), filled in by run/resolve_configs.
    self.resolved = {}
    self.add_all_configs()

  def build_started(self):
    with self.active_lock:
      self.active += 1

  def build_finished(self):
    with self.active_lock:
      self.active -= 1

  def current_jobs(self):
    # The CPU budget is split evenly across the builds currently running, so
    # the value is build_jobs while the pool is full and rises as builds
    # finish, up to the whole budget for the last build left running.
    with self.active_lock:
      active = self.active
    return max(1, math.ceil(self.budget / max(1, active)))

  # Keyed by canonical ABI name; self.resolved is the per-run map from that
  # name to its Glibc instance (which knows its selected gcc version).
  CMD_MAP = {
    "copylibs":
      (lambda self, abi : self.resolved[abi].copylibs(),
       []),
    "configure":
      (lambda self, abi : self.resolved[abi].configure(self.extra_config_opts),
       ["configure", "copylibs"]),
    "update-syscall-lists":
      (lambda self, abi : self.resolved[abi].update_syscall_lists(),
       ["configure", "copylibs", "update-syscall-lists"]),
    "make":
      (lambda self, abi : self.resolved[abi].build(),
       ["configure", "copylibs", "make"]),
    "check":
      (lambda self, abi : self.resolved[abi].check(),
       ["configure", "copylibs", "make", "check"]),
    "check-parallel":
      (lambda self, abi : self.resolved[abi].check_parallel(),
       ["configure", "copylibs", "make", "check-parallel"]),
    "check-abi":
      (lambda self, abi : self.resolved[abi].check_abi(),
       ["configure", "make", "check-abi"]),
    "update-abi":
      (lambda self, abi : self.resolved[abi].update_abi(),
       ["configure", "make", "update-abi"]),
    "bench-build":
      (lambda self, abi : self.resolved[abi].bench_build(),
       ["configure", "copylibs", "make", "bench-build"]),
  }

  def resolve_configs(self, requests, default_gccversion, check_compiler):
    """Each request may carry a trailing -gcc<version> selecting a gcc version
    for that ABI (overriding default_gccversion, which comes from the global
    --gccversion).  Returns (resolved, errors) where resolved maps each
    canonical name to its Glibc instance (a clone of the base config with its
    gccversion set) and errors is a list of human-readable messages for
    unknown ABIs and, when check_compiler is set, missing toolchains.  The
    order of requests is preserved and duplicates collapse."""
    resolved = {}
    errors = []
    for request in requests:
      base_name, gccversion = split_gccversion(request, default_gccversion)
      base = self.glibc_configs.get(base_name)
      if base is None:
        errors.append("error: unknown configuration '%s'" % request)
        continue
      glibc = copy.copy(base)
      glibc.gccversion = gccversion
      # A --clang build gets a directory of its own, next to the gcc one,
      # and one more with --clang-ld=bfd, so that it does not reconfigure
      # the lld build in place.
      if self.clang:
        clang_tag = '-clang' + self.clang[0] \
                    + ('-bfd' if self.clang_ld == 'bfd' else '')
      else:
        clang_tag = ''
      glibc.name = canonical_name(base_name, gccversion) + clang_tag
      # The system toolchain has no per-version installs to pick from.
      if check_compiler and self.system_gcc and gccversion:
        errors.append("error: %s: a gcc version can not be selected with "
                      "--system-gcc" % glibc.name)
        continue
      if check_compiler and not shutil.which(glibc.gcc_path()):
        errors.append("error: %s: gcc%s not found: %s"
                      % (glibc.name,
                         gccversion or (' (system)' if self.system_gcc
                                        else ' (default)'),
                         os.path.normpath(glibc.gcc_path())))
        continue
      resolved[glibc.name] = glibc
    return resolved, errors

  def run(self, opts, glibcs):
    if not glibcs:
      glibcs = sorted(self.glibc_configs.keys())

    action = opts.action

    def abiname(abi):
      return '{}{}'.format(abi,
                           '-{}'.format(opts.suffix) if opts.suffix else '')

    # Every build action configures from the glibc source tree, so its
    # configure script is a global prerequisite (the tree is the same for all
    # ABIs).  Check it once, before any build directory is touched, so a bad
    # -s or a stale configured path gives a clear message rather than a cryptic
    # "No such file or directory" once configure runs -- and does not wipe a
    # build directory on the way there.  The list and cleanup actions do not
    # build anything, so they need neither the source tree nor the toolchains.
    if action not in ("list", "cleanup"):
      configure = os.path.join(PATHS["srcdir"], "configure")
      if not os.path.isfile(configure):
        print("error: no glibc source tree at %s: %s not found "
              "(set it with -s or glibc-tools-config.py)"
              % (PATHS["srcdir"], configure))
        return 1

    # The list action takes its arguments as globs rather than as exact ABI
    # names, which is how a triple is searched for when only part of its
    # spelling is known.
    glob_errors = []
    if action == "list":
      glibcs, glob_errors = match_configs(glibcs, self.glibc_configs.keys())

    # The cleanup action also accepts directories, which is how builds whose
    # name no longer resolves as a configuration (a stale ABI name, or a
    # suffixed build made with -u) are removed.
    cleanup_dirs = []
    dir_errors = []
    if action == "cleanup":
      remaining = []
      for request in glibcs:
        # Tab completion of a directory leaves a trailing slash on the name.
        name = request.rstrip('/')
        if os.path.sep in name:
          path = os.path.expanduser(name)
          if os.path.isdir(path):
            cleanup_dirs.append(os.path.normpath(path))
          else:
            dir_errors.append("error: no such directory: %s" % request)
          continue
        base, _ = split_gccversion(name, '')
        if base in self.glibc_configs:
          remaining.append(name)
        elif os.path.isdir(os.path.join(PATHS['builddir'], name)):
          cleanup_dirs.append(
            os.path.normpath(os.path.join(PATHS['builddir'], name)))
        elif os.path.isdir(name):
          cleanup_dirs.append(os.path.normpath(name))
        else:
          remaining.append(name)
      glibcs = remaining
      # Duplicates collapse, as they do for ABI names during resolution.
      cleanup_dirs = list(dict.fromkeys(cleanup_dirs))

    # Resolve requested ABI names (which may carry a -gcc<version> tag) into
    # per-run Glibc instances, reporting unknown ABIs and missing toolchains
    # up front instead of letting them surface as opaque build failures.  The
    # list and cleanup actions only need the names, so they skip the
    # toolchain check.
    resolved, config_errors = self.resolve_configs(
      glibcs, opts.gccversion, action not in ("list", "cleanup"))
    config_errors = glob_errors + dir_errors + config_errors
    self.resolved = resolved
    glibcs = list(resolved.keys())

    # -k reuses each build directory in place instead of wiping and recreating
    # it, so a missing directory means there is nothing to keep.  Report it
    # clearly here rather than letting the build command fail later with a bare
    # "No such file or directory" when it cannot chdir into the directory (and,
    # for actions that make, silently starting a full build from scratch).
    if self.keep and action not in ("list", "cleanup"):
      present = []
      for abi in glibcs:
        if os.path.isdir(build_dir(abi)):
          present.append(abi)
        else:
          config_errors.append(
            "error: %s: no build directory to keep, run without -k first: %s"
            % (abiname(abi), os.path.normpath(build_dir(abi))))
      glibcs = present

    for msg in config_errors:
      print(msg)

    if action == "list":
      self.list_configs(glibcs)
      return len(config_errors)

    if action == "cleanup":
      self.cleanup_configs(glibcs, cleanup_dirs)
      return len(config_errors)

    if not glibcs:
      return len(config_errors) or 1

    # The steps required to reach the requested action, in canonical order.
    needed = set(self.CMD_MAP[action][1])
    steps = [act for act in ACTIONS if act in needed]

    if not self.keep:
      for abi in glibcs:
        remove_recreate_dirs(build_dir (abi))

    reporter = Reporter([(abi, abiname(abi)) for abi in glibcs], steps,
                        opts.resources)

    # Set on Ctrl-C so in-flight builds stop after their current step instead
    # of marching through the remaining ones.
    abort = threading.Event()

    # Collects the failing tests of any ABI whose check step fails.
    test_fails = {}

    # Per-ABI {step: Usage}, filled in as each step finishes.  Each run_abi
    # thread only touches its own entry, so no locking is needed.
    usages = {}

    # Run the whole step chain for a single ABI, stopping at the first failure
    # so a broken configure does not spawn a doomed make.  Pipelining per ABI
    # (rather than one action across all ABIs with a barrier between actions)
    # lets a build in its parallel make phase fill the cores left idle by
    # another build's serial configure phase, keeping the CPUs busy without
    # raising the peak number of concurrent jobs.  The reporter shows each
    # ABI's progress live as the steps complete.  Each ABI counts as an active
    # build for its whole lifetime so current_jobs() can spread the CPU budget
    # over however many builds are still running.
    def run_abi(abi):
      abi_usage = {}
      usages[abiname(abi)] = abi_usage
      self.build_started()
      try:
        for act in steps:
          if abort.is_set():
            return 1
          reporter.running(abi, act)
          cmd = self.CMD_MAP[act][0](self, abi)
          # With -k a stamped step whose command has not changed since its
          # last successful run is skipped, so a build-then-test workflow
          # does not pay for a full reconfigure per ABI again.
          if self.keep and act in STAMPED_ACTIONS and stamp_valid(abi, act, cmd):
            reporter.skipped(abi, act)
            continue
          # A --test check is one make per test.
          per_test = act in TEST_ACTIONS and self.tests
          statuses, usage = run_cmd(abi, act, cmd if per_test else [cmd],
                                    abort)
          resultcode = next((status for status in statuses if status), 0)
          abi_usage[act] = usage
          if abort.is_set():
            return 1
          if act in TEST_ACTIONS:
            # The per-subdirectory tests targets of a --subdir run exit 0
            # even when tests fail (only the whole-suite check target greps
            # its summary), so the summary decides the step's result, or
            # with --test the verdict of each test.
            if per_test:
              tests = failing_single_tests(abi, self.tests, statuses,
                                           self.run_built_tests == 'yes')
            else:
              tests = failing_tests(abi, self.subdirs)
            if tests:
              test_fails[abiname(abi)] = tests
              resultcode = resultcode or 1
          reporter.finished(abi, act, resultcode == 0, usage)
          if resultcode != 0:
            return 1
          if act in STAMPED_ACTIONS:
            write_stamp(abi, act, cmd)
        return 0
      finally:
        self.build_finished()

    failures = 0
    errors = []
    start_time = time.monotonic()
    # Walking /proc only pays for itself when the peak is going to be reported;
    # the per-step usage comes from the kernel for free either way.
    sampler = MemorySampler() if opts.resources else None
    if sampler:
      sampler.start()
    with concurrent.futures.ThreadPoolExecutor(max_workers=self.parallelize) \
         as executor:
      future_to_abi = {executor.submit(run_abi, abi) : abi for abi in glibcs}
      try:
        for future in concurrent.futures.as_completed(future_to_abi):
          abi = future_to_abi[future]
          try:
            failures += future.result()
          except Exception as exc:
            reporter.failed(abi)
            errors.append('%r generated an exception: %s' % (abiname(abi), exc))
            failures += 1
      except KeyboardInterrupt:
        # Drop the queued builds and stop the running ones; the executor's
        # shutdown then only waits for the already-signalled builds to exit.
        abort.set()
        if sampler:
          sampler.done.set()
        for future in future_to_abi:
          future.cancel()
        raise
    total_elapsed = time.monotonic() - start_time
    peak_rss = sampler.stop() if sampler else 0

    # Printed after the live block so the messages land below it, not amid it.
    for msg in errors:
      print(msg)
    for name in sorted(test_fails):
      tests = test_fails[name]
      print('%s%s: %d test failure%s%s'
            % (bcolors.FAIL, name, len(tests), '' if len(tests) == 1 else 's',
               bcolors.ENDC))
      for line in tests:
        print('  ' + line)

    print_summary(steps, usages, total_elapsed, peak_rss, opts.resources)

    # Configs that could not be resolved (unknown ABI or missing toolchain)
    # were never built but must still make the invocation fail.
    return failures + len(config_errors)


  def add_config(self, **args):
    """Add an individual build configuration."""
    cfg = Config(self, **args)
    if cfg.name in self.configs:
      print('error: duplicate config %s' % cfg.name)
      sys.exit(1)
    self.configs[cfg.name] = cfg
    for c in cfg.all_glibcs:
      if c.name in self.glibc_configs:
        print('error: duplicate glibc config %s' % c.name)
        sys.exit(1)
      self.glibc_configs[c.name] = c


  def add_all_configs(self):
    """Add all known glibc build configurations."""
    self.add_config(arch='aarch64',
                    os_name='linux-gnu',
                    glibcs=[{'cfg' : ['--enable-memory-tagging']},
                            {'variant': 'disable-multi-arch',
                             'cfg' : ["--disable-multi-arch"]}])
    self.add_config(arch='aarch64_be',
                    os_name='linux-gnu')
    self.add_config(arch='arc',
                    os_name='linux-gnu')
    self.add_config(arch='arc',
                    os_name='linux-gnuhf')
    self.add_config(arch='arceb',
                    os_name='linux-gnu')
    self.add_config(arch='alpha',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant': 'ev6', 'ccopts': '-mcpu=ev6'},
                            {'variant': 'ev67', 'ccopts': '-mcpu=ev67'}])
    self.add_config(arch='arm',
                    os_name='linux-gnueabi',
                    glibcs=[{},
                            {'arch' : 'armv7a', 'ccopts': '-march=armv7-a'}])
    self.add_config(arch='arm',
                    os_name='linux-gnueabihf',
                    glibcs=[{},
                            {'arch' : 'armv5',
                             'ccopts': '-march=armv5te -mfpu=vfpv3'},
                            {'arch' : 'armv6',
                             'ccopts': '-march=armv6 -mfpu=vfpv3'},
                            {'arch' : 'armv6t2',
                             'ccopts': '-march=armv6t2 -mfpu=vfpv3'},
                            {'arch' : 'armv7a',
                             'ccopts': '-march=armv7-a -mfpu=vfpv3'},
                            {'arch' : 'armv7a',
                             'ccopts': '-march=armv7-a -mfpu=vfpv3',
                             'variant' : 'disable-multi-arch',
                             'cfg'  : ["--disable-multi-arch"]},
                            {'arch' : 'armv7a-thumb',
                             'ccopts': '-march=armv7-a -mfpu=vfpv3 -mthumb'},
                            {'arch' : 'armv7a-neon',
                             'ccopts': '-march=armv7-a -mfpu=neon'},
                            {'arch' : 'armv7a-neonhard',
                             'ccopts': '-march=armv7-a -mfpu=neon -mfloat-abi=hard'},
                            {'arch' : 'armv7a-neonvfpv4',
                             'ccopts': '-march=armv7-a -mfpu=neon-vfpv4'},
                            {'arch' : 'armv7a-neonhardvpfv4',
                             'ccopts': '-march=armv7-a -mfpu=neon-vfpv4 -mfloat-abi=hard'}])
    self.add_config(arch='armeb',
                    os_name='linux-gnueabihf',
                    glibcs=[{},
                            {'arch' : 'armeb-v5',
                             'ccopts': '-march=armv5te -mfpu=vfpv3'},
                            {'arch' : 'armeb-v6',
                             'ccopts': '-march=armv6 -mfpu=vfpv3'},
                            {'arch' : 'armeb-v6t2',
                             'ccopts': '-march=armv6t2 -mfpu=vfpv3'},
                            {'arch' : 'armeb-v7a',
                             'ccopts': '-march=armv7-a -mfpu=vfpv3'},
                            {'arch' : 'armeb-v7a',
                             'ccopts': '-march=armv7-a -mfpu=vfpv3',
                             'variant' : 'disable-multi-arch',
                             'cfg'  : ["--disable-multi-arch"]},
                            {'arch' : 'armeb-v7a-neon',
                             'ccopts': '-march=armv7-a -mfpu=neon'},
                            {'arch' : 'armeb-v7neonhard',
                             'ccopts': '-march=armv7-a -mfpu=neon -mfloat-abi=hard'}])
    self.add_config(arch='hppa',
                    os_name='linux-gnu')
    self.add_config(arch='ia64',
                    os_name='linux-gnu')
    self.add_config(arch='i686',
                    os_name='gnu')
    self.add_config(arch='m68k',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant': 'm68030', 'ccopts': '-mcpu=68030'},
                            {'variant': 'm68040', 'ccopts': '-mcpu=68040'},
                            {'variant': 'm68060', 'ccopts': '-mcpu=68060'}])
    self.add_config(arch='m68k',
                    os_name='linux-gnu',
                    variant='coldfire')
    self.add_config(arch='m68k',
                    os_name='linux-gnu',
                    variant='coldfire-soft')
    self.add_config(arch='loongarch32',
                    os_name='linux-gnuf64')
    self.add_config(arch='loongarch32',
                    os_name='linux-gnusf')
    self.add_config(arch='loongarch64',
                    os_name='linux-gnuf64')
    self.add_config(arch='loongarch64',
                    os_name='linux-gnu',
                    variant='lp64s')
    self.add_config(arch='microblaze',
                    os_name='linux-gnu')
    self.add_config(arch='microblazeel',
                    os_name='linux-gnu')
    self.add_config(arch='mips64',
                    os_name='linux-gnu',
                    glibcs=[{'arch': 'mips64-n32',
                             'ccopts': '-mabi=n32'},
                            {'arch': 'mips',
                             'ccopts': '-mabi=32'},
                            {'arch': 'mips',
                             'variant' : 'mips16',
                             'ccopts': '-mabi=32 -mips16'},
                            {'arch': 'mips64',
                             'ccopts': '-mabi=64'}])
    self.add_config(arch='mips64',
                    os_name='linux-gnu',
                    variant='soft',
                    glibcs=[{'arch': 'mips', 'variant' : 'soft', 'ccopts': '-mabi=32'},
                            {'arch': 'mips64', 'variant' : 'soft', 'ccopts' :'-mabi=64'},
                            {'arch': 'mips64-n32', 'variant' : 'soft', 'ccopts' :'-mabi=n32'}])
    self.add_config(arch='mips64el',
                    os_name='linux-gnu',
                    glibcs=[{'arch': 'mips64el-n32',
                             'ccopts' : '-mabi=n32'},
                            {'arch': 'mipsel',
                             'ccopts': '-mabi=32'},
                            {'arch': 'mipsel',
                             'variant' : 'mips16',
                             'ccopts': '-mabi=32 -mips16'},
                            {'arch': 'mips64el',
                             'ccopts': '-mabi=64'}])
    self.add_config(arch='mipsisa64r5el',
                    os_name='linux-gnu',
                    glibcs=[{'arch': 'mipsisa64r5el',
                             'ccopts': '-mabi=64'},
                            {'arch': 'mipsisa64r5el',
                             'variant': "micromips",
                             'ccopts': '-mabi=64 -mmicromips'},
                            {'arch': 'mipsisa32r5el',
                             'ccopts': '-mabi=32'},
                            {'arch': 'mipsisa32r5el',
                             'variant': "micromips",
                             'ccopts': '-mabi=32 -mmicromips'},
                            {'arch': 'mipsisa64r5el-n32',
                             'ccopts': '-mabi=n32'},
                            {'arch': 'mipsisa64r5el-n32',
                             'variant': 'micromips',
                             'ccopts': '-mabi=n32 -mmicromips'}])
    self.add_config(arch='mipsisa64r6el',
                    os_name='linux-gnu',
                    glibcs=[{'arch': 'mipsisa64r6el'},
                            {'arch': 'mipsisa32r6el',
                             'ccopts': '-mabi=32'},
                            {'arch': 'mipsisa64r6el-n64',
                             'ccopts': '-mabi=64'}])
    self.add_config(arch='nios2',
                    os_name='linux-gnu')
    self.add_config(arch='or1k',
                    os_name='linux-gnu',
                    glibcs=[{'variant': 'soft'},
                            {'variant': 'hard',  'ccopts': '-mhard-float'}])
    self.add_config(arch='powerpc',
                    os_name='linux-gnu',
                    variant='soft')
    self.add_config(arch='powerpc',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant': 'power4',  'ccopts': '-mcpu=power4',  'cfg' : ["--with-cpu=power4"]},
                            {'variant': 'power5',  'ccopts': '-mcpu=power5',  'cfg' : ["--with-cpu=power5"]},
                            {'variant': 'power5+', 'ccopts': '-mcpu=power5+', 'cfg' : ["--with-cpu=power5+"]},
                            {'variant': 'power6',  'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6"]},
                            {'variant': 'power6x', 'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6"]},
                            {'variant': 'power7',  'ccopts': '-mcpu=power7',  'cfg' : ["--with-cpu=power7"]},
                            {'variant': 'power8',  'ccopts': '-mcpu=power8',  'cfg' : ["--with-cpu=power8"]},
                            {'variant': 'power9',  'ccopts': '-mcpu=power9',  'cfg' : ["--with-cpu=power9"]},
                            {'variant': 'power10',  'ccopts': '-mcpu=power10',  'cfg' : ["--with-cpu=power10"]},
                            {'variant': 'power4-disable-multi-arch',  'ccopts': '-mcpu=power4',  'cfg' : ["--with-cpu=power4",  "--disable-multi-arch"]},
                            {'variant': 'power5-disable-multi-arch',  'ccopts': '-mcpu=power5',  'cfg' : ["--with-cpu=power5",  "--disable-multi-arch"]},
                            {'variant': 'power5+-disable-multi-arch', 'ccopts': '-mcpu=power5+', 'cfg' : ["--with-cpu=power5+", "--disable-multi-arch"]},
                            {'variant': 'power6-disable-multi-arch',  'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6",  "--disable-multi-arch"]},
                            {'variant': 'power6x-disable-multi-arch', 'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6",  "--disable-multi-arch"]},
                            {'variant': 'power7-disable-multi-arch',  'ccopts': '-mcpu=power7',  'cfg' : ["--with-cpu=power7",  "--disable-multi-arch"]},
                            {'variant': 'power8-disable-multi-arch',  'ccopts': '-mcpu=power8',  'cfg' : ["--with-cpu=power8",  "--disable-multi-arch"]}])
    self.add_config(arch='powerpc64',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant': 'power4',  'ccopts': '-mcpu=power4',  'cfg' : ["--with-cpu=power4"]},
                            {'variant': 'power5',  'ccopts': '-mcpu=power5',  'cfg' : ["--with-cpu=power5"]},
                            {'variant': 'power5+', 'ccopts': '-mcpu=power5+', 'cfg' : ["--with-cpu=power5+"]},
                            {'variant': 'power6',  'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6"]},
                            {'variant': 'power6x', 'ccopts': '-mcpu=power6x', 'cfg' : ["--with-cpu=power6x"]},
                            {'variant': 'power7',  'ccopts': '-mcpu=power7',  'cfg' : ["--with-cpu=power7"]},
                            {'variant': 'power8',  'ccopts': '-mcpu=power8',  'cfg' : ["--with-cpu=power8"]},
                            {'variant': 'power4-disable-multi-arch',  'ccopts': '-mcpu=power4',  'cfg' : ["--with-cpu=power4",  "--disable-multi-arch"]},
                            {'variant': 'power5-disable-multi-arch',  'ccopts': '-mcpu=power5',  'cfg' : ["--with-cpu=power5",  "--disable-multi-arch"]},
                            {'variant': 'power5+-disable-multi-arch', 'ccopts': '-mcpu=power5+', 'cfg' : ["--with-cpu=power5+", "--disable-multi-arch"]},
                            {'variant': 'power6-disable-multi-arch',  'ccopts': '-mcpu=power6',  'cfg' : ["--with-cpu=power6",  "--disable-multi-arch"]},
                            {'variant': 'power6x-disable-multi-arch', 'ccopts': '-mcpu=power6x', 'cfg' : ["--with-cpu=power6x", "--disable-multi-arch"]},
                            {'variant': 'power7-disable-multi-arch',  'ccopts': '-mcpu=power7',  'cfg' : ["--with-cpu=power7",  "--disable-multi-arch"]},
                            {'variant': 'power8-disable-multi-arch',  'ccopts': '-mcpu=power8',  'cfg' : ["--with-cpu=power8",  "--disable-multi-arch"]},
                            {'variant': 'disable-multi-arch', 'cfg' : ["--disable-multi-arch"]}])
    self.add_config(arch='powerpc64le',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant': 'power8', 'ccopts': '-mcpu=power8', 'cfg' : ["--with-cpu=power8"]},
                            {'variant': 'power9', 'ccopts': '-mcpu=power9', 'cfg' : ["--with-cpu=power9"]},
                            {'variant': 'power10', 'ccopts': '-mcpu=power10', 'cfg' : ["--with-cpu=power10"]},
                            {'variant': 'power7-disable-multi-arch', 'ccopts': '-mcpu=power7', 'cfg' : ["--with-cpu=power7", "--disable-multi-arch"]},
                            {'variant': 'power8-disable-multi-arch', 'ccopts': '-mcpu=power8', 'cfg' : ["--with-cpu=power8", "--disable-multi-arch"]},
                            {'variant': 'power9-disable-multi-arch', 'ccopts': '-mcpu=power9', 'cfg' : ["--with-cpu=power9", "--disable-multi-arch"]},
                            {'variant': 'power10-disable-multi-arch', 'ccopts': '-mcpu=power10', 'cfg' : ["--with-cpu=power10", "--disable-multi-arch"]},
                            {'variant': 'disable-multi-arch', 'cfg' : ["--disable-multi-arch"]}])
    self.add_config(arch='riscv32',
                    os_name='linux-gnu',
                    variant='rv32imac-ilp32')
    self.add_config(arch='riscv32',
                    os_name='linux-gnu',
                    variant='rv32imafdc-ilp32')
    self.add_config(arch='riscv32',
                    os_name='linux-gnu',
                    variant='rv32imafdc-ilp32d')
    self.add_config(arch='riscv64',
                    os_name='linux-gnu',
                    variant='rv64imac-lp64')
    self.add_config(arch='riscv64',
                    os_name='linux-gnu',
                    variant='rv64imafdc-lp64')
    self.add_config(arch='riscv64',
                    os_name='linux-gnu',
                    variant='rv64imafdc-lp64d')
    self.add_config(arch='s390x',
                    os_name='linux-gnu',
                    glibcs=[{},
                            {'variant' : 'disable-multi-arch', 'cfg' : ['--disable-multi-arch']},
                            {'variant': 'z900', 'ccopts': '-march=z900'}, # arch5
                            {'variant': 'z10', 'ccopts': '-march=z10'},   # arch8
                            {'variant': 'z196', 'ccopts': '-march=z196'}, # arch9
                            {'variant': 'z13', 'ccopts': '-march=z13'},   # arch?
                            {'arch'   : 's390', 'ccopts': '-m31'},
                            {'arch'   : 's390', 'variant' : 'disable-multi-arch', 'cfg' : ['--disable-multi-arch'], 'ccopts' : '-m31'}])
    self.add_config(arch='csky',
                    os_name='linux-gnuabiv2',
                    variant='soft')
    self.add_config(arch='csky',
                    os_name='linux-gnuabiv2')
    self.add_config(arch='sh3',
                    os_name='linux-gnu')
    self.add_config(arch='sh3eb',
                    os_name='linux-gnu')
    self.add_config(arch='sh4',
                    os_name='linux-gnu')
    self.add_config(arch='sh4eb',
                    os_name='linux-gnu')
    self.add_config(arch='sh4',
                    os_name='linux-gnu',
                    variant='soft')
    self.add_config(arch='sh4eb',
                    os_name='linux-gnu',
                    variant='soft')
    self.add_config(arch='sparc64',
                    os_name='linux-gnu',
                    glibcs=[{'ccopts' : "-mcpu=niagara"},
                            {'arch': 'sparc',
                             'ccopts': '-m32 -mlong-double-128 -mcpu=leon3'},
                            {'arch': 'sparcv8',
                             'ccopts': '-m32 -mlong-double-128 -mcpu=leon3'},
                            {'arch': 'sparcv9',
                             'ccopts': '-m32 -mlong-double-128 -mcpu=v9'}],
                    extra_glibcs=[{'variant': 'disable-multi-arch',
                                   'cfg': ['--disable-multi-arch']},
                                  {'variant': 'disable-multi-arch',
                                   'arch': 'sparcv9',
                                   'ccopts': '-m32 -mlong-double-128 -mcpu=v9',
                                   'cfg': ['--disable-multi-arch']}])
    self.add_config(arch='x86_64',
                    os_name='gnu')
    self.add_config(arch='x86_64',
                    os_name='linux-gnu',
                    glibcs=[{'cfg': [], 'ccopts' : '-march=x86-64'},
                            {'variant': 'x32', 'ccopts': '-mx32'},
                            {'arch': 'i686', 'ccopts': '-m32 -march=i686'},
                            {'variant': 'v2', 'ccopts' : '-march=x86-64-v2'},
                            {'variant': 'v3', 'ccopts' : '-march=x86-64-v3'},
                            {'variant': 'v4', 'ccopts' : '-march=x86-64-v4'}],
                    extra_glibcs=[{'variant': 'disable-multi-arch',
                                   'ccopts' : '-march=x86-64',
                                   'cfg': ['--disable-multi-arch']},
                                  {'variant': 'v2-disable-multi-arch',
                                   'ccopts' : '-march=x86-64-v2',
                                   'cfg': ['--disable-multi-arch']},
                                  {'variant': 'v3-disable-multi-arch',
                                   'ccopts' : '-march=x86-64-v3',
                                   'cfg': ['--disable-multi-arch']},
                                  {'variant': 'v4-disable-multi-arch',
                                   'ccopts' : '-march=x86-64-v4',
                                   'cfg': ['--disable-multi-arch']},
                                  {'variant': 'disable-multi-arch',
                                   'arch': 'i686',
                                   'ccopts': '-m32 -march=i686',
                                   'cfg': ['--disable-multi-arch']},
                                  {'arch': 'i486',
                                   'ccopts': '-m32 -march=i486'},
                                  {'arch': 'i586',
                                   'ccopts': '-m32 -march=i586'},
                                  {'variant': 'fp',
                                   'arch': 'i686',
                                   'ccopts': '-m32 -march=i686 -fno-omit-frame-pointer'},
                                  {'variant': 'sse',
                                   'arch': 'i686',
                                   'ccopts': '-m32 -march=i686 -msse2 -mfpmath=sse'}])

  def list_configs(self, glibcs):
    for abi in glibcs:
      print(abi)

  def cleanup_configs(self, glibcs, dirs):
    def cleanup(name, builddir, logprefix):
      removed = []
      if os.path.isdir(builddir):
        remove_dirs(builddir)
        removed.append('build directory')
      logs = glob.glob(PATHS['logsdir'] + '/' + logprefix + '_*')
      for log in logs:
        try:
          os.remove(log)
        except OSError:
          pass
      if logs:
        removed.append('%d log file%s' % (len(logs),
                                          '' if len(logs) == 1 else 's'))
      return '%s: %s' % (name,
                         'removed ' + ' and '.join(removed) if removed
                         else 'nothing to remove')

    def cleanup_abi(abi):
      return cleanup(abi + SUFFIX, build_dir(abi), abi + SUFFIX)

    def cleanup_dir(directory):
      return cleanup(directory, directory, os.path.basename(directory))

    tasks = [(cleanup_abi, abi) for abi in glibcs] \
            + [(cleanup_dir, directory) for directory in dirs]
    workers = min(len(tasks), available_cpus()) if tasks else 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) \
         as executor:
      for line in executor.map(lambda task: task[0](task[1]), tasks):
        print(line)


class Glibc:
  """A configuration for building glibc."""

  def __init__(self, compiler, arch=None, os_name=None, variant=None,
               cfg=None, ccopts=None):
    """Initialize a Glibc object."""
    self.ctx = compiler.ctx
    self.compiler = compiler
    if arch is None:
      self.arch = compiler.arch
    else:
      self.arch = arch
    if os_name is None:
      self.os = compiler.os
    else:
      self.os = os_name
    self.variant = variant
    if variant is None:
      self.name = '%s-%s' % (self.arch, self.os)
    else:
      self.name = '%s-%s-%s' % (self.arch, self.os, variant)
    self.triplet = '%s-glibc-%s' % (self.arch, self.os)
    self.host_triplet = '%s-%s' % (self.arch, self.os)
    if cfg is None:
      self.cfg = []
    else:
      self.cfg = cfg
    self.ccopts = ccopts
    # gcc version selected for this build ('' for the default toolchain); set
    # per requested ABI by Context.resolve_configs.
    self.gccversion = ''

  def compiler_bindir(self):
    return '%s%s/%s/bin' % (PATHS["compilers"], self.gccversion,
                            self.compiler.name)

  def tool_path(self, tool):
    """Return the program of a cross-compilation tool."""
    if self.ctx.system_gcc:
      return system_tool(self.compiler, tool)
    return '%s/%s-%s' % (self.compiler_bindir(), self.compiler.triplet, tool)

  def gcc_path(self):
    return self.tool_path('gcc')

  def gcc_query(self, option):
    """What the ABI's gcc prints for OPTION, '' if it fails."""
    try:
      return subprocess.check_output([self.gcc_path(), option],
                                     stderr=subprocess.DEVNULL,
                                     universal_newlines=True)
    except (OSError, subprocess.CalledProcessError):
      return ''

  def clang_target(self):
    return '%s-%s' % (self.compiler.arch, self.compiler.os)

  def clang_llvm_runtime(self):
    """Whether the --clang toolchain defaults to the LLVM runtimes
    (compiler-rt, libunwind and libc++) rather than to the GNU ones."""
    key = (self.ctx.clang[1], self.clang_target())
    if key not in self.ctx.clang_llvm_runtime:
      clang = os.path.join(self.ctx.clang[1], 'bin', 'clang')
      try:
        rtlib = subprocess.check_output(
          [clang, '--target=%s' % self.clang_target(),
           '-print-libgcc-file-name'],
          stderr=subprocess.DEVNULL, universal_newlines=True)
      except (OSError, subprocess.CalledProcessError):
        rtlib = ''
      self.ctx.clang_llvm_runtime[key] = \
        os.path.basename(rtlib.strip()).startswith('libclang_rt')
    return self.ctx.clang_llvm_runtime[key]

  def clang_cmd(self, tool):
    """The --clang compiler standing for gcc (or g++).

    It takes the libgcc, libstdc++, kernel headers and binutils of the ABI's
    gcc, so that only the compiler differs from the gcc build, except for
    the linker: clang's ld.lld by default, or that gcc's ld with
    --clang-ld=bfd.  A clang that defaults to the LLVM runtimes
    (compiler-rt, libunwind and libc++) keeps them instead: it only takes
    the sysroot (kernel headers) of the gcc, not its install directory, so
    that nothing of libgcc or libstdc++ is found.  The -fuse-ld option goes
    in a config file, since on the command line clang warns that it is
    unused when compiling, which -Werror turns into an error.  It is set
    even for lld, as clang may have been built with another default linker.
    """
    prefix = self.ctx.clang[1]
    flags =['--target=%s' % self.clang_target()]
    if not self.clang_llvm_runtime():
      for line in self.gcc_query('-print-search-dirs').splitlines():
        if line.startswith('install: '):
          flags.append('--gcc-install-dir=%s'
                       % os.path.normpath(line[len('install: '):]))
    sysroot = self.gcc_query('-print-sysroot').strip()
    if sysroot:
      flags.append('--sysroot=%s' % os.path.normpath(sysroot))
    if self.ctx.clang_ld == 'bfd':
      # A gcc in PATH may find ld in PATH as well, printing a bare "ld".
      ld = self.gcc_query('-print-prog-name=ld').strip()
      if os.path.isabs(ld):
        flags.append('-B%s/' % os.path.dirname(os.path.normpath(ld)))
    config = os.path.join(build_dir (self.name), 'clang-ld.cfg')
    os.makedirs(os.path.dirname(config), exist_ok=True)
    with open(config, 'w') as f:
      f.write('-fuse-ld=%s\n' % self.ctx.clang_ld)
    flags.append('--config=%s' % config)
    clang = os.path.join(prefix, 'bin',
                         'clang++' if tool == 'g++' else 'clang')
    return ' '.join([clang] + flags)

  def tool_name(self, tool):
    """Return the name of a cross-compilation tool, with its ccopts."""
    if self.ctx.clang and tool in ('gcc', 'g++'):
      ctool = self.clang_cmd(tool)
    elif self.ctx.clang and self.ctx.clang_ld == 'lld' and tool == 'ld':
      # configure checks LD to tell lld (with-lld) from GNU ld.
      ctool = os.path.join(self.ctx.clang[1], 'bin', 'ld.lld')
    else:
      ctool = self.tool_path(tool)
    if self.ccopts and (tool == 'gcc' or tool == 'g++'):
      ctool = '%s %s' % (ctool, self.ccopts)
    return ctool

  def configure(self, extra_config_opts):
    cmd = [PATHS["srcdir"] + '/configure',
           '--prefix=/usr',
           '--build=%s' % build_triplet(),
           '--host=%s' % self.host_triplet,
           'CC=%s' % self.tool_name('gcc'),
           'CXX=%s' % self.tool_name('g++'),
           'AR=%s' % self.tool_name('ar'),
           'AS=%s' % self.tool_name('as'),
           'LD=%s' % self.tool_name('ld'),
           'NM=%s' % self.tool_name('nm'),
           'OBJCOPY=%s' % self.tool_name('objcopy'),
           'OBJDUMP=%s' % self.tool_name('objdump'),
           'RANLIB=%s' % self.tool_name('ranlib'),
           'READELF=%s' % self.tool_name('readelf'),
           'STRIP=%s' % self.tool_name('strip')]
    if self.os == 'gnu':
       cmd += ['MIG=%s' % self.tool_name('mig')]
    cmd = cmd + extra_config_opts
    cmd += self.cfg
    return cmd

  def lib_name(self, lib):
    cmd = self.tool_name("gcc") + " -print-file-name={}".format(lib)
    stdout = subprocess.getoutput(cmd)
    return stdout if os.path.exists (stdout) else ""

  def copylibs(self):
    libgcc = ""
    for version in [ 1, 2, 4 ]:
      libgcc = self.lib_name("libgcc_s.so.{}".format(version))
      if libgcc:
        break
    libstdcxx = self.lib_name("libstdc++.so.6")
    # A compiler with the LLVM runtime unwinds with libunwind instead, as
    # configure records.
    libunwind = ""
    try:
      with open(os.path.join(build_dir (self.name), 'config.make')) as f:
        if any(re.match(r'have-cc-with-libunwind\s*=\s*yes\s*$', line)
               for line in f):
          libunwind = self.lib_name("libunwind.so.1")
    except OSError:
      pass
    libs = [libgcc, libstdcxx, libunwind]
    # And its C++ tests run with libc++.
    if self.ctx.clang and self.clang_llvm_runtime():
      libs += [self.lib_name("libc++.so.1"), self.lib_name("libc++abi.so.1")]
    libs = [lib for lib in libs if lib]
    return ["cp"] + libs + [build_dir (self.name)]

  def build(self):
    return ['make',
            '-j%d' % (self.ctx.current_jobs())]

  def timeoutfactor_opt(self):
    if self.ctx.timeoutfactor:
      return ['TIMEOUTFACTOR=%s' % (self.ctx.timeoutfactor)]
    return []

  def subdir_targets(self):
    return ['%s/tests' % d for d in self.ctx.subdirs]

  def test_cmds(self):
    """One make per --test test: "make test t=" with -t, otherwise the
    sub-make of that rule aimed at the program rather than its output."""
    jobs = '-j%d' % (self.ctx.current_jobs())
    if self.ctx.run_built_tests == 'yes':
      return [['make', 'test', 't=%s' % test, jobs] + self.timeoutfactor_opt()
              for test in self.ctx.tests]
    builddir = build_dir (self.name)
    srcdir, test_vars = read_test_vars(builddir)
    cmds = []
    for test in self.ctx.tests:
      subdir = os.path.dirname(test)
      cmds.append(['make', '-r', jobs, '-C', os.path.join(srcdir, subdir),
                   'objdir=%s' % builddir, 'subdir=%s' % subdir, '..=../']
                  + test_vars + [os.path.join(builddir, test)])
    return cmds

  def check(self):
    if self.ctx.tests:
      return self.test_cmds()
    return ['make'] \
           + (self.subdir_targets() or ['check']) \
           + ['run-built-tests=%s' % (self.ctx.run_built_tests),
              '-j%d' % (self.ctx.current_jobs())] + self.timeoutfactor_opt()

  def check_parallel(self):
    # A --test run is one make per test, with nothing to serialize.
    if self.ctx.tests:
      return self.test_cmds()
    # check-parallel is 'make serialize-tests=no tests', so a --subdir run
    # restricts it by driving the subdirectory tests targets directly with
    # the same serialize-tests=no.
    if self.ctx.subdirs:
      targets = ['serialize-tests=no'] + self.subdir_targets()
    else:
      targets = ['check-parallel']
    return ['make'] + targets \
           + ['run-built-tests=%s' % (self.ctx.run_built_tests),
              '-j%d' % (self.ctx.current_jobs())] + self.timeoutfactor_opt()

  def check_abi(self):
    return ['make',
            'check-abi',
            '-j%d' % (self.ctx.current_jobs())]

  def update_abi(self):
    return ['make',
            'update-abi',
            '-j%d' % (self.ctx.current_jobs())]

  def bench_build(self):
    return ['make',
            'bench-build',
            '-j%d' % (self.ctx.current_jobs())]

  def update_syscall_lists(self):
    return ['make',
            'update-syscall-lists']


def parallelize_type(string):
  if string == 'auto':
    return ['auto']
  fields = string.split(':')
  if len(fields) == 1:
    return [ int(fields[0]), 1 ]
  return [ int(fields[0]), int(fields[1]) ]

def available_cpus():
  try:
    return len(os.sched_getaffinity(0))
  except AttributeError:
    return os.cpu_count() or 1

# Upper bound on the make -j jobs per build that "-p auto" targets.  Newer
# glibc versions build well in parallel but different ABIs takes different
# times to build, so running one build per core (make -j1) leaves cores idle
# once the short builds are done and only the long ones remain.  Giving each
# build a healthy make -j and running fewer of them concurrently keeps those
# trailing builds spread across the freed cores; this is a good sweet spot
# before the serial link/ar steps of a single build limit its own speedup.
JOBS_PER_BUILD = 6

DEFAULT_OVERCOMMIT=40

def default_jobs_per_build(ncpus):
  # Default make -j per build for "-p auto".  On machines with few cores the
  # JOBS_PER_BUILD sweet spot is tuned down to half the cores so that at least
  # a couple of builds still run concurrently instead of collapsing into a
  # single serial build.
  return min(JOBS_PER_BUILD, max(1, ncpus // 2))

def auto_parallelize(nconfigs, overcommit=0, jobs_per_build=None):
  # Autotune the number of ABIs built in parallel and the make -j jobs given
  # to each build from the number of ABIs to build and the available CPUs.
  # Aim for jobs_per_build jobs per build and run as many such builds as the
  # CPU budget (the CPU count plus the overcommit) allows, capped by the
  # number of configurations, then hand each build an even share of the
  # budget.  The overcommit keeps the CPUs busy during the mostly serial
  # configure phases without heavily oversubscribing the already
  # well-parallelized builds.
  ncpus = available_cpus()
  nconfigs = max(1, nconfigs)
  if jobs_per_build is None:
    jobs_per_build = default_jobs_per_build(ncpus)
  jobs_per_build = max(1, jobs_per_build)
  budget = max(1, round(ncpus * (1 + overcommit / 100)))
  parallelize = max(1, min(nconfigs, budget // jobs_per_build))
  # Round the per-build jobs up so the overcommit is not lost to integer
  # division: with 24 CPUs the 10% budget of 26 must show up as an extra -j
  # (3 builds of -j9) rather than being floored back to -j8.
  build_jobs = max(1, math.ceil(budget / parallelize))
  return [ parallelize, build_jobs ]

# Cap the --help width so the text does not stretch across the full width of a
# wide terminal, matching the fixed-width help of coreutils tools (ls --help);
# narrower terminals are still honoured.
HELP_WIDTH = 80

class CappedHelpFormatter(argparse.HelpFormatter):
  def __init__(self, *args, **kwargs):
    kwargs.setdefault('width',
                      min(shutil.get_terminal_size().columns - 2, HELP_WIDTH))
    super().__init__(*args, **kwargs)

def get_parser():
  parser = argparse.ArgumentParser(description=__doc__,
                                   formatter_class=CappedHelpFormatter)
  parser.add_argument('-p', dest='parallelize',
                      help='Parallel builds and make -j of each, as '
                           'PARALLEL[:JOBS], or "auto" to fit the ABIs to '
                           'the cpus (default: %(default)s)',
                      type=parallelize_type, default="auto")
  parser.add_argument('--overcommit', dest='overcommit',
                      help='CPU overcommit percentage of "-p auto" '
                           '(default: %(default)s)',
                      type=float, default=DEFAULT_OVERCOMMIT)
  parser.add_argument('--jobs-per-build', dest='jobs_per_build',
                      help='make -j per build "-p auto" aims for (default: '
                           'from the cpu count)',
                      type=int, default=None)
  parser.add_argument('-r', dest='resources',
                      help='Also report the CPU time and memory of each build',
                      action='store_true', default=False)
  parser.add_argument('-k', dest='keep',
                      help='Keep the build directories, skipping an unchanged '
                           'configure and copylibs',
                      action='store_true', default=False)
  parser.add_argument('-t', dest='run_built_tests',
                      help='Run the built tests',
                      action='store_true', default=False)
  parser.add_argument('--timeoutfactor', dest='timeoutfactor',
                      help='TIMEOUTFACTOR of the tests', default='')
  parser.add_argument('--subdir', dest='subdirs', action='append', default=[],
                      metavar='SUBDIR',
                      help='Restrict the check actions to "make SUBDIR/tests".  '
                           'May be repeated or comma-separated')
  parser.add_argument('--test', dest='tests', action='append', default=[],
                      metavar='SUBDIR/TEST',
                      help='Restrict the check actions to single tests '
                           '(nptl/tst-robust8), only built without -t.  May '
                           'be repeated or comma-separated')
  parser.add_argument('-s', dest='srcdir', default='',
                      help='glibc source tree, a plain name being looked up '
                           'beside the configured one')
  parser.add_argument('-u', dest='suffix', default='',
                      help='Suffix of the build directory and log names')
  parser.add_argument('--enable-stack-protector', dest='enable_stackprot',
                      help='Stack protector (default: %(default)s)',
                      choices=('no', 'yes', 'all', 'strong'), default='all')
  parser.add_argument('--disable-default-pie', dest='disable_pie',
                      help='Build without default PIE',
                      action='store_true', default=False)
  parser.add_argument('--enable-bind-now', dest='enable_bind_now',
                      help='Bind now (default: %(default)s)',
                      choices=('yes', 'no'), default='yes')
  parser.add_argument('--enable-profile', dest='enable_profile',
                      help='Profiling libraries (default: %(default)s)',
                      choices=('yes', 'no'), default='no')
  parser.add_argument('--enable-fortify-source', dest='enable_fortify',
                      help='_FORTIFY_SOURCE level (default: %(default)s)',
                      choices=('1', '2', '3', 'yes', 'no'), default='2')
  parser.add_argument('--disable-multi-arch', dest='enable_multiarch',
                      help='Disable the ifunc-selected implementations',
                      action='store_false', default=True)
  parser.add_argument('--disable-werror', dest='disable_werror',
                      help='Do not build with -Werror',
                      action='store_true', default=False)
  parser.add_argument('--disable-hardcoded-path-in-tests', dest='hardcoded',
                      help='Do not hardcode the build tree in the tests',
                      action='store_false', default=True)
  parser.add_argument('--enable-kernel', dest='with_kernel', metavar='VERSION',
                      help='Oldest supported kernel')
  parser.add_argument('--gccversion', dest='gccversion',
                      help='gcc version of every ABI (an ABI may carry its '
                           'own as -gcc<version>)',
                      default='')
  parser.add_argument('--system-gcc', dest='system_gcc',
                      help='Use the <arch>-<os>-gcc in PATH (gcc for the '
                           'build machine) and its tools',
                      action='store_true', default=False)
  parser.add_argument('--clang', dest='clang', metavar='VERSION', nargs='?',
                      const='', default=None,
                      help='Build with clang VERSION of ~/.glibc-tools.ini '
                           '(default: the last one configured) and the '
                           'binutils of the ABI\'s gcc')
  parser.add_argument('--clang-ld', dest='clang_ld', choices=('lld', 'bfd'),
                      default=None,
                      help='Linker for --clang: clang\'s ld.lld (default) or '
                           'the ld of the ABI\'s gcc')
  parser.add_argument('--enable-sframe', dest='enable_sframe',
                      help='Build with --enable-sframe',
                      action='store_true', default=False)
  parser.add_argument('--cflags', dest='cflags',
                      help='CFLAGS and CXXFLAGS of the build', default='')
  parser.add_argument('--test_cc', dest='test_cc',
                      help='C compiler of the tests (TEST_CC)',
                      default='')
  parser.add_argument('--test_cxx', dest='test_cxx',
                      help='C++ compiler of the tests (TEST_CXX)',
                      default='')
  parser.add_argument('action', metavar='action',
                      help='One of: ' + ', '.join(ACTIONS),
                      choices=ACTIONS)
  parser.add_argument('configs',
                      help='ABIs (x86_64-linux-gnu) or ABI groups, '
                           '-gcc<version> picking a gcc version; globs for '
                           'list, and build directories too for cleanup',
                      nargs='*')
  return parser


def main(argv):
  parser = get_parser()
  # A bare --clang would take the action that follows it as its VERSION.
  argv = ['--clang=' if arg == '--clang' and following in ACTIONS else arg
          for arg, following in zip(argv, argv[1:] + [''])]
  opts = parser.parse_args(argv)

  # Tab completion of a directory leaves a trailing slash on the name.
  opts.subdirs = [s.rstrip('/') for arg in opts.subdirs
                  for s in arg.split(',') if s.rstrip('/')]
  if opts.subdirs and opts.action not in TEST_ACTIONS:
    parser.error('--subdir only applies to the %s actions'
                 % ' and '.join(TEST_ACTIONS))
  opts.tests = [test for arg in opts.tests for test in arg.split(',') if test]
  if opts.tests and opts.action not in TEST_ACTIONS:
    parser.error('--test only applies to the %s actions'
                 % ' and '.join(TEST_ACTIONS))
  if opts.tests and opts.subdirs:
    parser.error('--test can not be used with --subdir')
  if opts.system_gcc and opts.gccversion:
    parser.error('--gccversion can not be used with --system-gcc')

  read_config (opts.srcdir, opts.suffix)

  # tst-foo.c and tst-foo.out name the test as well.
  tests = []
  for test in opts.tests:
    test = test[2:] if test.startswith('./') else test
    for suffix in ('.c', '.out'):
      if test.endswith(suffix):
        test = test[:-len(suffix)]
    # The subdirectory is where the test is built: nptl/tst-robust7, not
    # sysdeps/pthread/tst-robust7.
    subdir, _, name = test.partition('/')
    if not name or '/' in name \
       or not os.path.isfile(os.path.join(PATHS['srcdir'], subdir,
                                          'Makefile')):
      parser.error('--test %s: expected SUBDIR/TEST, SUBDIR being the glibc '
                   'subdirectory the test is built in (nptl/tst-robust8)'
                   % test)
    tests.append(test)
  opts.tests = list(dict.fromkeys(tests))

  if opts.clang is not None:
    if not CLANG:
      parser.error('--clang: no clang in ~/.glibc-tools.ini, add one with '
                   'glibc-tools-config.py --clang VERSION PATH')
    opts.clang = opts.clang or list(CLANG)[-1]
    if opts.clang not in CLANG:
      parser.error('--clang %s: not in ~/.glibc-tools.ini (has %s)'
                   % (opts.clang, ', '.join(CLANG)))
    clang = os.path.join(CLANG[opts.clang], 'bin', 'clang')
    if not os.access(clang, os.X_OK):
      parser.error('--clang %s: %s not found' % (opts.clang, clang))
    opts.clang_ld = opts.clang_ld or 'lld'
    lld = os.path.join(CLANG[opts.clang], 'bin', 'ld.lld')
    if opts.clang_ld == 'lld' and not os.access(lld, os.X_OK):
      parser.error('--clang %s: %s not found, use --clang-ld=bfd'
                   % (opts.clang, lld))
  elif opts.clang_ld is not None:
    parser.error('--clang-ld: only valid with --clang')

  configs = expand_configs(opts.configs)

  autotuned = opts.parallelize == ['auto']
  if autotuned:
    opts.parallelize = auto_parallelize(len(configs), opts.overcommit,
                                        opts.jobs_per_build)

  if opts.action not in ("list", "cleanup"):
    parallelize, build_jobs = opts.parallelize
    prefix = "auto-parallelize" if autotuned else "parallelize"
    if parallelize > 1:
      msg = "%s: %d ABIs in parallel, make -j%d each (up to -j%d as builds " \
            "finish)" % (prefix, parallelize, build_jobs,
                         parallelize * build_jobs)
    else:
      msg = "%s: 1 ABI at a time, make -j%d" % (prefix, build_jobs)
    print(msg)

  ctx = Context(opts)
  failures = ctx.run(opts, configs)
  sys.exit(1 if failures else 0)

if __name__ == "__main__":
  try:
    main(sys.argv[1:])
  except KeyboardInterrupt:
    print('\n' + bcolors.WARNING + 'Interrupted, aborting builds.' + bcolors.ENDC)
    sys.exit(130)
