#! /usr/bin/env python3

"""
glibc-tools configuration script, sets user config file for
toolchain, build, logs, and compilers directory, the identity
glibc-dev.py credits in a Reviewed-by trailer, the machine or qemu
command glibc-dev.py runs the tests of each build tree with, and the clang
installs of glibc-tools.py --clang.
"""

import sys
import os
import argparse
import configparser

CFGPATH = "~/.glibc-tools.ini"

SETTINGS = ('srcdir', 'builddir', 'logsdir', 'compilers', 'reviewer')

def get_parser():
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument('-s', dest='srcdir',
                      help='GLIBC source directory to use',
                      default=None)
  parser.add_argument('-b', dest='builddir',
                      help='Build directory to use',
                      default=None)
  parser.add_argument('-l', dest='logsdir',
                      help='Directory to dump build/check logs',
                      default=None)
  parser.add_argument('-c', dest='compilers',
                      help='Base directory where to find compilers',
                      default=None)
  parser.add_argument('-r', dest='reviewer', metavar='IDENTITY',
                      help='Identity to credit in a Reviewed-by trailer, as '
                           '"Name <mail>"',
                      default=None)
  parser.add_argument('--ssh', dest='ssh', metavar='TREE=MACHINE',
                      action='append', default=[],
                      help='Have glibc-dev.py --ssh run the tests of build '
                           'tree TREE (a directory name under the build '
                           'directory, or a glob such as "aarch64*") on '
                           'MACHINE over ssh; an empty MACHINE ("TREE=") '
                           'drops the entry.  May be given several times')
  parser.add_argument('--qemu', dest='qemu', metavar='TREE=COMMAND',
                      action='append', default=[],
                      help='Likewise under qemu-user, COMMAND being what '
                           'glibc-dev.py --qemu takes ("aarch64", a qemu '
                           'command line, or "binfmt" to run the tests as '
                           'they are through the binfmt_misc of the kernel)')
  parser.add_argument('--clang', dest='clang', nargs=2, action='append',
                      metavar=('VERSION', 'PATH'), default=[],
                      help='Install prefix of the clang glibc-tools.py '
                           '--clang VERSION builds with; the last one set is '
                           'the default, and an empty PATH drops it.  May be '
                           'given several times')
  return parser

def set_clangs(parser, cfg, entries):
  """Record the VERSION PATH pairs of --clang, the last one set going last:
  a bare glibc-tools.py --clang builds with that one."""
  for version, path in entries:
    version = version.strip()
    if not version:
      parser.error('--clang expects a VERSION, got %r' % version)
    if not cfg.has_section('clang'):
      cfg.add_section('clang')
    cfg.remove_option('clang', version)
    if path:
      path = os.path.abspath(os.path.expanduser(path))
      if not os.access(os.path.join(path, 'bin', 'clang'), os.X_OK):
        parser.error('--clang %s: no bin/clang under %s' % (version, path))
      cfg.set('clang', version, path)

def set_mappings(parser, cfg, section, entries):
  """Record the TREE=VALUE entries of --ssh/--qemu in their section, an
  empty value removing the tree's entry."""
  for entry in entries:
    tree, sep, value = entry.partition('=')
    if not sep or not tree.strip():
      parser.error('--%s expects TREE=..., got %r' % (section, entry))
    tree, value = tree.strip(), value.strip()
    if not cfg.has_section(section):
      cfg.add_section(section)
    if value:
      cfg.set(section, tree, value)
    else:
      cfg.remove_option(section, tree)

def main(argv):
  parser = get_parser()
  opts = parser.parse_args(argv)

  cfgpath = os.path.expanduser(CFGPATH)
  cfg = configparser.RawConfigParser()
  # Build tree names are kept as spelled: glibc-dev.py matches them as is.
  cfg.optionxform = str
  # Keep the settings that were not given: they are set one at a time as they
  # come up, and rewriting the file from scratch would drop the others.  An
  # explicitly empty value ("-s ''") still clears one.
  cfg.read(cfgpath)
  if not cfg.has_section('glibc-tools'):
    cfg.add_section('glibc-tools')

  for setting in SETTINGS:
    value = getattr(opts, setting)
    if value is not None:
      cfg.set('glibc-tools', setting, value)
    elif not cfg.has_option('glibc-tools', setting):
      cfg.set('glibc-tools', setting, '')

  # Where glibc-dev.py runs the tests of each build tree.
  set_mappings(parser, cfg, 'ssh', opts.ssh)
  set_mappings(parser, cfg, 'qemu', opts.qemu)
  set_clangs(parser, cfg, opts.clang)

  with open(cfgpath, 'w') as cfgfile:
    cfg.write(cfgfile)

if __name__ == "__main__":
  main(sys.argv[1:])
