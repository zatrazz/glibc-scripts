#!/usr/bin/python3
"""Strip build-many-glibcs toolchains in place to save space.

Each DIR is an installed configuration, such as
compilers/16/x86_64-linux-gnu; directories that are not a toolchain are
skipped, so globs like 'compilers/*/*/' work.

Host programs and libraries are stripped with the host strip, and target
files (sysroot, libgcc, crt*.o) with the toolchain's <triplet>-strip, or
with the one of the same configuration from another GCC version if it is
missing.  Object files and archives only lose their debug information.
Hard links are kept, and files already stripped are skipped unless --force
is given.

--prune also removes what building and testing glibc never uses: share/,
the GCC plugin headers, .la files, lto-dump, gprofng, and the sysroot
profiling archives, usr/share and gconv modules (so -pg can no longer link
against the sysroot libc).
"""

import argparse
import concurrent.futures
import glob
import os
import shutil
import struct
import subprocess
import sys
import tempfile

ET_REL, ET_EXEC, ET_DYN = 1, 2, 3

# Big files (cc1, cc1plus, lto1) get a strip run of their own.
BIG_FILE = 4 << 20
BATCH = 32


def elf_type(path):
  """Return the ELF e_type, 'ar' for an archive, or None."""
  try:
    with open(path, 'rb') as f:
      head = f.read(18)
  except OSError:
    return None
  if head.startswith(b'!<arch>\n'):
    return 'ar'
  if len(head) < 18 or head[:4] != b'\x7fELF':
    return None
  order = 'little' if head[5] == 1 else 'big'
  return int.from_bytes(head[16:18], order)


def section_names(read):
  """Return the section names of the ELF image read with READ (offset,
  size), or None if it can not be parsed."""
  try:
    ident = read(0, 64)
    is64 = ident[4] == 2
    e = '<' if ident[5] == 1 else '>'
    if is64:
      shoff, = struct.unpack_from(e + 'Q', ident, 0x28)
      shentsize, shnum, shstrndx = struct.unpack_from(e + 'HHH', ident, 0x3a)
      shdr = e + 'IIQQQQIIQQ'
    else:
      shoff, = struct.unpack_from(e + 'I', ident, 0x20)
      shentsize, shnum, shstrndx = struct.unpack_from(e + 'HHH', ident, 0x2e)
      shdr = e + 'IIIIIIIIII'
    if shoff == 0:
      return []
    first = struct.unpack(shdr, read(shoff, struct.calcsize(shdr)))
    # Extended numbering: the real counts live in section 0.
    if shnum == 0:
      shnum = first[5]
    if shstrndx == 0xffff:
      shstrndx = first[6]
    table = read(shoff, shentsize * shnum)
    headers = [struct.unpack_from(shdr, table, i * shentsize)
               for i in range(shnum)]
    strtab = headers[shstrndx]
    names = read(strtab[4], strtab[5])
  except (struct.error, IndexError):
    return None
  result = []
  for h in headers:
    end = names.find(b'\0', h[0])
    result.append(names[h[0]:end].decode('latin-1'))
  return result


def file_section_names(path):
  try:
    with open(path, 'rb') as f:
      def read(offset, size):
        f.seek(offset)
        return f.read(size)
      return section_names(read)
  except OSError:
    return None


def archive_members(path):
  """Yield the ELF members of an ar archive as bytes."""
  with open(path, 'rb') as f:
    data = f.read()
  pos = 8
  while pos + 60 <= len(data):
    size = int(data[pos + 48:pos + 58].decode('ascii').strip() or 0)
    member = data[pos + 60:pos + 60 + size]
    if member[:4] == b'\x7fELF':
      yield member
    pos += 60 + size + (size & 1)


def strippable(names, options):
  if names is None:
    return True
  for n in names:
    if n.startswith(('.debug', '.zdebug', '.gnu.debuglto_')):
      return True
    if n == '.symtab' and options != ('--strip-debug',):
      return True
  return False


def has_work(path, kind, options):
  """Whether strip with OPTIONS would remove anything from PATH."""
  if kind == 'ar':
    try:
      return any(strippable(section_names(
                              lambda o, n, m=m: m[o:o + n]), options)
                 for m in archive_members(path))
    except (OSError, ValueError):
      return True
  return strippable(file_section_names(path), options)


def find_triplet(root):
  gccs = glob.glob(os.path.join(root, 'bin', '*-glibc-*-gcc'))
  if len(gccs) != 1:
    return None
  return os.path.basename(gccs[0])[:-len('-gcc')]


def find_target_strip(root, triplet):
  """Return the toolchain strip, or None if it is missing or dangling."""
  for path in (os.path.join(root, 'bin', triplet + '-strip'),
               os.path.join(root, triplet, 'bin', 'strip')):
    if os.path.isfile(path) and os.access(path, os.X_OK):
      return path
  return None


def fallback_strip(root, triplet, tmpdir):
  """Return a copy of the strip of the same configuration from another GCC
  version (which a concurrent run may be rewriting) and its path, or
  (None, None)."""
  cfg = os.path.basename(root)
  parent = os.path.dirname(root)
  candidates = []
  for base in (parent, os.path.dirname(parent)):
    candidates += sorted(glob.glob(os.path.join(base, '*', cfg, 'bin',
                                                triplet + '-strip')),
                         reverse=True)
    candidates.append(os.path.join(base, cfg, 'bin', triplet + '-strip'))
  real_root = os.path.realpath(root) + os.sep
  for c in candidates:
    if (os.path.isfile(c) and os.access(c, os.X_OK)
        and not os.path.realpath(c).startswith(real_root)):
      fd, copy = tempfile.mkstemp(dir=tmpdir, prefix=triplet + '-strip-')
      os.close(fd)
      shutil.copy2(c, copy)
      return copy, c
  return None, None


def is_target(rel, triplet):
  parts = rel.split(os.sep)
  if parts[0] == 'sysroot':
    return True
  if parts[0] == triplet and len(parts) > 1 and parts[1].startswith('lib'):
    return True
  # lib/gcc/<triplet>/<version>/ is target code, except the host plugin/.
  if parts[:3] == ['lib', 'gcc', triplet] and len(parts) > 4:
    return parts[4] != 'plugin'
  return False


def strip_options(kind, rel):
  if kind in ('ar', ET_REL):
    return ('--strip-debug',)
  if kind == ET_DYN and '.so' in os.path.basename(rel):
    return ('--strip-unneeded',)
  return ('--strip-all',)


def du(root):
  out = subprocess.run(['du', '-s', '--block-size=1M', root],
                       capture_output=True, text=True, check=True).stdout
  return int(out.split()[0])


def run_strip(tool, options, batch):
  r = subprocess.run([tool] + list(options) + batch,
                     capture_output=True, text=True)
  return r.returncode, r.stderr


def prune(root, triplet, opts, log):
  patterns = ['share',
              'lib/gcc/%s/*/plugin/include' % triplet,
              'bin/%s-lto-dump' % triplet,
              'bin/*gprofng*', 'bin/%s-gp-*' % triplet,
              'lib/*gprofng*', 'etc/gprofng.rc',
              'sysroot/usr/share',
              'sysroot/usr/lib*/gconv']
  victims = [v for pat in patterns
             for v in sorted(glob.glob(os.path.join(root, pat)))]
  for dirpath, _, files in os.walk(os.path.join(root, 'sysroot')):
    victims += [os.path.join(dirpath, f) for f in sorted(files)
                if f.endswith('_p.a')]
  for dirpath, _, files in os.walk(root):
    victims += [os.path.join(dirpath, f) for f in sorted(files)
                if f.endswith('.la')]
  nfiles = 0
  for v in victims:
    if os.path.isdir(v) and not os.path.islink(v):
      log.append('  remove %s/' % os.path.relpath(v, root))
      if not opts.dry_run:
        shutil.rmtree(v)
    elif os.path.lexists(v):
      nfiles += 1
      if not opts.dry_run:
        os.unlink(v)
  if nfiles:
    log.append('  remove %d other files (lto-dump, gprofng, *_p.a, .la)'
               % nfiles)


def process(root, opts, pool, tmpdir):
  """Strip one toolchain, submitting the strip runs to POOL.  Return (exit
  status, output lines, MiB before, MiB after), the sizes None if
  skipped."""
  log = []
  root = os.path.normpath(os.path.expanduser(root))
  triplet = find_triplet(root)
  if triplet is None:
    return 0, ['%s: skipped, not a toolchain' % root], None, None
  host_strip = shutil.which('strip')
  target_strip = find_target_strip(root, triplet)
  # Only the toolchain's own strip (not a fallback) is stripped at the end.
  own_strip = target_strip
  rc = 0
  if target_strip is None:
    target_strip, origin = fallback_strip(root, triplet, tmpdir)
    if target_strip:
      log.append('  no working %s-strip, using %s for the target files'
                 % (triplet, origin))
  before = du(root)

  if opts.prune:
    prune(root, triplet, opts, log)

  # The strip in use can not rewrite itself (ETXTBSY), so skip it here.
  seen = set()
  if target_strip:
    st = os.stat(target_strip)
    seen.add((st.st_dev, st.st_ino))

  jobs = {}
  skipped_target = 0
  clean = 0
  for dirpath, _, files in os.walk(root):
    for name in files:
      path = os.path.join(dirpath, name)
      if os.path.islink(path):
        continue
      st = os.lstat(path)
      if (st.st_dev, st.st_ino) in seen:
        continue
      kind = elf_type(path)
      if kind is None:
        continue
      seen.add((st.st_dev, st.st_ino))
      rel = os.path.relpath(path, root)
      options = strip_options(kind, rel)
      if is_target(rel, triplet):
        if target_strip is None:
          skipped_target += 1
          continue
        tool = target_strip
      else:
        tool = host_strip
      if not opts.force and not has_work(path, kind, options):
        clean += 1
        continue
      jobs.setdefault((tool, options), []).append((st.st_size, path))

  if target_strip is None:
    dangling = [os.path.relpath(p, root)
                for p in glob.glob(os.path.join(root, 'bin', '*'))
                if os.path.islink(p) and not os.path.exists(p)]
    log.append('  WARNING: no working %s-strip%s; %d target files left '
               'unstripped' % (triplet,
                               ' (%d dangling links in bin/, e.g. %s -> %s)'
                               % (len(dangling), dangling[0],
                                  os.readlink(os.path.join(root, dangling[0])))
                               if dangling else '', skipped_target))
    rc = 1

  futures = []
  for (tool, options), files in sorted(jobs.items()):
    log.append('  %s %s: %d files' % (os.path.basename(tool),
                                      ' '.join(options), len(files)))
    if opts.dry_run:
      continue
    files.sort(reverse=True)
    big = [p for size, p in files if size >= BIG_FILE]
    small = [p for size, p in files if size < BIG_FILE]
    batches = [[p] for p in big]
    batches += [small[i:i + BATCH] for i in range(0, len(small), BATCH)]
    futures += [pool.submit(run_strip, tool, options, b) for b in batches]
  if clean:
    log.append('  %d files already stripped' % clean)

  failures = [err.strip() for rc_, err in (f.result() for f in futures)
              if rc_ != 0]
  # Not if it links into a binutils build tree outside the toolchain.
  real_strip = os.path.realpath(own_strip) if own_strip else None
  if (real_strip and not opts.dry_run
      and real_strip.startswith(os.path.realpath(root) + os.sep)
      and (opts.force
           or has_work(real_strip, ET_EXEC, ('--strip-all',)))):
    rc_, err = run_strip(host_strip, ['--strip-all'], [real_strip])
    if rc_ != 0:
      failures.append(err.strip())

  for err in failures:
    log.append('  strip error: %s' % err)
  if failures:
    rc = 1
  after = du(root)
  log.insert(0, '%s: %s -> %s' % (root, size_str(before), size_str(after)))
  return rc, log, before, after


def size_str(mib):
  return '%.1f GiB' % (mib / 1024) if mib >= 1024 else '%d MiB' % mib


def main():
  parser = argparse.ArgumentParser(
    description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument('-n', dest='dry_run', action='store_true',
                      help='only show what would be done')
  parser.add_argument('-p', dest='parallel', type=int, default=4,
                      help='toolchains at once (default: %(default)s)')
  parser.add_argument('-j', dest='jobs', type=int, default=os.cpu_count(),
                      help='strip processes at once, over all toolchains '
                           '(default: %(default)s)')
  parser.add_argument('--prune', action='store_true',
                      help='also remove what glibc never uses (see above)')
  parser.add_argument('--force', action='store_true',
                      help='also strip files that look stripped')
  parser.add_argument('dirs', nargs='+', metavar='DIR')
  opts = parser.parse_args()

  # A toolchain given twice (through a symlink) is processed once.
  dirs = list(dict.fromkeys(os.path.realpath(os.path.expanduser(d))
                            for d in opts.dirs))
  rc = 0
  count = total_before = total_after = 0
  with tempfile.TemporaryDirectory(prefix='strip-toolchain-') as tmpdir, \
       concurrent.futures.ThreadPoolExecutor(max(1, opts.jobs)) as pool, \
       concurrent.futures.ThreadPoolExecutor(max(1, opts.parallel)) as tcs:
    futures = [tcs.submit(process, d, opts, pool, tmpdir) for d in dirs]
    for f in concurrent.futures.as_completed(futures):
      try:
        status, log, before, after = f.result()
      except Exception as exc:
        status, log, before, after = 1, ['error: %r' % exc], None, None
      rc |= status
      print('\n'.join(log), flush=True)
      if before is not None:
        count += 1
        total_before += before
        total_after += after

  if count:
    total = 'total: %d toolchain%s, ' % (count, '' if count == 1 else 's')
    if opts.dry_run:
      print(total + '%s (dry run)' % size_str(total_before))
    else:
      reclaimed = total_before - total_after
      print(total + '%s -> %s, %s reclaimed (%.1f%%)'
            % (size_str(total_before), size_str(total_after),
               size_str(reclaimed),
               100.0 * reclaimed / total_before if total_before else 0.0))
  sys.exit(rc)


if __name__ == '__main__':
  main()
