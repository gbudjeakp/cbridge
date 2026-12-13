"""PlatformIO runs this when it finds the cbridge library (see library.json).

The library has no sources of its own: cbridge.h and cbridge.cpp are generated into
the build directory, and only if a C file of the project includes cbridge.h.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile

Import("env", "pio_lib_builder")  # noqa: F821  (provided by PlatformIO/SCons)
from SCons.Script import ARGUMENTS, COMMAND_LINE_TARGETS, DefaultEnvironment  # noqa: E402

library = pio_lib_builder  # noqa: F821
env = DefaultEnvironment()  # the script gets the library's own copy; we need the project's

SCRIPT_DIR = library.path
PROJECT_DIR = os.path.abspath(env.subst("$PROJECT_DIR"))
OUTPUT_DIR = os.path.join(os.path.abspath(env.subst("$BUILD_DIR")), "cbridge")
LIB_DIR = os.path.join(OUTPUT_DIR, "lib")
SHIM_DIR = os.path.join(OUTPUT_DIR, "include")
SOURCE_DIR = os.path.join(OUTPUT_DIR, "src")  # translated copies of the project's C files
# These describe the project to editors, which show the C files as written.
FOR_EDITOR = bool({"idedata", "__idedata", "compiledb"} & set(COMMAND_LINE_TARGETS))
LIBCLANG = "libclang==18.1.1"
# Flags followed by a separate argument that matter for parsing headers.
PAIR_FLAGS = ("-include", "-isystem", "-iquote", "-idirafter", "-iprefix",
              "-iwithprefix", "-iwithprefixbefore", "-imacros")
# Used when libclang has no backend for the real chip (Xtensa: ESP8266, ESP32).
# Only headers are parsed, so any target with the same type sizes will do.
STAND_IN_TARGET = "riscv32-unknown-elf"


def use_libclang():
    """Make clang.cindex importable.

    It is kept in a folder of its own, shared by all projects, so PlatformIO's Python
    environment stays as it is.
    """
    target = os.path.join(env.subst("$PROJECT_CORE_DIR"), ".cache", "cbridge",
                          LIBCLANG.replace("==", "-"))
    if not os.path.isdir(target):
        print("cbridge: downloading %s (only once)..." % LIBCLANG)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        # install next to the target, then rename: another build may be doing the same
        tmp = tempfile.mkdtemp(dir=os.path.dirname(target))
        try:
            python = env.subst("$PYTHONEXE")
            if run([python, "-m", "pip", "--version"]).returncode:
                run([python, "-m", "venv", os.path.join(tmp, "venv")])
                python = os.path.join(tmp, "venv", "Scripts" if os.name == "nt" else "bin", "python")
            result = run([python, "-m", "pip", "install", "--no-deps", "--target",
                          os.path.join(tmp, "packages"), LIBCLANG])
            if result.returncode:
                raise RuntimeError("cbridge: could not install %s:\n%s" % (LIBCLANG, result.stderr))
            try:
                os.rename(os.path.join(tmp, "packages"), target)
            except OSError:
                if not os.path.isdir(target):
                    raise
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    sys.path.insert(0, target)


def run(command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True,
                          env=dict(os.environ, **env["ENV"]), **kwargs)


def compiler_info(cxx, machine_flags):
    """Target triple, include dirs and predefined macros of the real compiler.

    libclang must see the same types (uint32_t, size_t, ...) as the compiler that
    builds the wrappers.
    """
    triple = run([cxx, "-dumpmachine"] + machine_flags).stdout.strip()
    out = run([cxx, "-E", "-x", "c++", "-", "-v"] + machine_flags, input="").stderr
    dirs, active = [], False
    for line in out.splitlines():
        if line.startswith("#include <...>"):
            active = True
        elif line.startswith("End of search list"):
            break
        elif active and line.startswith(" "):
            dirs.append(os.path.normpath(line.strip()))
    macros = {}
    for line in run([cxx, "-dM", "-E", "-x", "c++", "-"] + machine_flags, input="").stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and "(" not in parts[1]:
            macros[parts[1]] = parts[2] if len(parts) > 2 else ""
    return triple, dirs, macros


def enum_flag(cxx, flags):
    """Whether small enums take one byte, which changes the size of classes using them."""
    flags = [f for f in flags if f.startswith("-m") or f.endswith("short-enums")]
    short = run([cxx, "-x", "c++", "-fsyntax-only", "-"] + flags,
                input="enum e { a }; char check[sizeof(e) == 1 ? 1 : -1];\n").returncode == 0
    return "-fshort-enums" if short else "-fno-short-enums"


def target_args(triple, machine_flags, macros):
    """Arguments making libclang behave like the real compiler, best match first."""
    import clang.cindex as ci

    types = ["-D%s=%s" % kv for kv in sorted(macros.items())
             if kv[0].startswith("__") and kv[0].endswith("_TYPE__")]
    if "__GNUC__" in macros:  # some cores refuse old GCC versions
        types.append("-fgnuc-version=" + ".".join(
            macros.get(m, "0") for m in ("__GNUC__", "__GNUC_MINOR__", "__GNUC_PATCHLEVEL__")))
    everything = ["-U__riscv"] + [
        "-D%s=%s" % kv for kv in sorted(macros.items())
        if not kv[0].startswith(("__STDC", "__cpp_", "__cplusplus", "__has_", "__GXX_",
                                 "__GNUG__"))]
    for args in (["--target=" + triple] + machine_flags + types,
                 ["--target=" + triple] + types,
                 ["--target=" + STAND_IN_TARGET] + everything):
        try:
            tu = ci.Index.create().parse("check.cpp", args=args + ["-w"],
                                         unsaved_files=[("check.cpp", "int x;\n")])
        except ci.TranslationUnitLoadError:
            continue
        if not [d for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]:
            return args
    raise RuntimeError("cbridge: libclang cannot parse code for target '%s'" % triple)


def flag_list():
    """Compiler flags as plain strings, with two-part flags kept together."""
    flags = []
    for scope in ("CCFLAGS", "CXXFLAGS", "CPPFLAGS"):
        for flag in env.Flatten([env.get(scope, [])]):
            flags += shlex.split(env.subst(str(flag))) if " " in str(flag) else [env.subst(str(flag))]
    return flags


def define_args():
    """-D arguments; SCons stores values quoted for the shell, so unquote them."""
    out = []
    for d in env.get("CPPDEFINES", []):
        pairs = d.items() if isinstance(d, dict) else [d if isinstance(d, (list, tuple)) else (d, None)]
        for pair in pairs:
            name, value = (tuple(pair) + (None,))[:2]
            if not env.subst(str(name)).strip():
                continue
            if value is None:
                out.append("-D%s" % env.subst(str(name)))
                continue
            value = env.subst(str(value))
            try:
                value = " ".join(shlex.split(value)) if "\\" in value or "'" in value else value
            except ValueError:
                pass
            out.append("-D%s=%s" % (name, value))
    return out


def include_dirs():
    dirs = [env.subst(str(p)) for p in env.Flatten([env.get("CPPPATH", [])])]
    for name in ("$PROJECT_INCLUDE_DIR", "$PROJECT_SRC_DIR"):
        dirs.append(env.subst(name))
    for builder in env.GetLibBuilders():
        if builder is not library:
            dirs += [env.subst(str(d)) for d in builder.get_include_dirs()]
    # some platforms escape their paths for the shell: F401R\\(B-C-D-E\\)T
    dirs = [d if os.path.isdir(d) else re.sub(r"\\([()])", r"\1", d) for d in dirs]
    return list(dict.fromkeys(dirs))


def clang_args():
    flags, machine_flags, parse_flags = flag_list(), [], []
    i = 0
    while i < len(flags):
        flag = flags[i]
        if flag in PAIR_FLAGS and i + 1 < len(flags):
            parse_flags += flags[i:i + 2]
            i += 1
        elif flag.startswith("-m"):
            machine_flags.append(flag)
        elif flag.startswith(("-I", "-D", "-U", "-isystem", "-iprefix", "-iwithprefix", "@")):
            # include dirs are often passed via response files (e.g. Renesas, ESP32 cores)
            parse_flags.append(flag)
        i += 1
    cxx = shlex.split(env.subst("$CXX"))[0]
    triple, system_dirs, macros = compiler_info(cxx, machine_flags)
    args = target_args(triple, machine_flags, macros) + [enum_flag(cxx, flags)]
    standard = [f for f in flags if f.startswith("-std=") and "++" in f]
    args += [standard[-1] if standard else "-std=gnu++17", "-w", "-ferror-limit=0"]
    args += parse_flags + define_args()
    for d in include_dirs():
        args += ["-I", d]
    for d in system_dirs:
        args += ["-isystem", d]
    return args


def project_sources():
    """The project's C files, or None if they do not use cbridge."""
    from cbridge_scan import Sources

    dirs = [env.subst("$PROJECT_SRC_DIR"), env.subst("$PROJECT_INCLUDE_DIR")]
    if "test" in env["BUILD_TYPE"]:
        dirs.append(env.subst("$PROJECT_TEST_DIR"))
    # libraries in the project's lib/ count as its C code only if they use cbridge too
    lib_dir = env.GetProjectConfig().get("platformio", "lib_dir")
    for name in sorted(os.listdir(lib_dir)) if os.path.isdir(lib_dir) else ():
        path = os.path.join(lib_dir, name)
        if os.path.realpath(path) != os.path.realpath(SCRIPT_DIR) and \
                "cbridge.h" in Sources.from_dirs([path]).includes:
            dirs.append(path)
    sources = Sources.from_dirs(dirs)
    # C files that build_src_filter leaves out are not part of this build
    src_dir = os.path.abspath(dirs[0])
    built = {os.path.join(src_dir, os.path.normpath(p))
             for p in env.MatchSourceFiles(src_dir, env.get("SRC_FILTER"))}
    sources = Sources({path: text for path, text in sources.texts.items()
                       if path.endswith(".h") or os.path.abspath(path) in built or
                       not os.path.abspath(path).startswith(src_dir + os.sep)})
    return sources if "cbridge.h" in sources.includes else None


def generate(sources):
    use_libclang()
    import cbridge_core

    bridge = cbridge_core.Bridge(clang_args(), sources)
    header, cpp, skipped = bridge.generate()
    for problem in bridge.diagnostics:
        if "file not found" in problem:
            print("cbridge: warning: %s" % problem)
    # GCC-only code in toolchain headers is common and harmless; mention it only when relevant
    if bridge.diagnostics and (bridge.warnings or int(ARGUMENTS.get("PIOVERBOSE", 0))):
        print("cbridge: clang reported %d parse errors (generation continued); "
              "first: %s" % (len(bridge.diagnostics), bridge.diagnostics[0]))
    for warning in bridge.warnings:
        print("cbridge: warning: %s" % warning)

    changed = cbridge_core.write_if_changed(os.path.join(LIB_DIR, "cbridge.h"), header)
    changed |= cbridge_core.write_if_changed(os.path.join(LIB_DIR, "cbridge.cpp"), cpp)
    cbridge_core.write_if_changed(os.path.join(LIB_DIR, "SKIPPED.txt"), skipped)
    for shim in bridge.shims:
        # lets C write '#include <Servo.h>': only project C files see this directory
        # (editors may also use it for C++ files, which need the real header)
        cbridge_core.write_if_changed(
            os.path.join(SHIM_DIR, shim), '#ifdef __cplusplus\n#include_next <%s>\n#else\n'
            '#include "cbridge.h"\n#endif\n' % shim)
    translated = bridge.translated()
    # a file that includes a translated header must find that copy, so it needs one too
    copies = translated
    if any(path.endswith(".h") for path in translated):
        copies = {path: translated.get(path, text) for path, text in bridge.originals.items()}
        copies.update(translated)
    # an old copy would win over the original file
    current = {copy_of(path) for path in copies}
    for folder, _, names in os.walk(SOURCE_DIR):
        for name in names:
            if os.path.join(folder, name) not in current:
                os.remove(os.path.join(folder, name))
    for path, text in copies.items():
        cbridge_core.write_if_changed(copy_of(path), '#line 1 "%s"\n%s' % (
            display_path(path).replace("\\", "/"), text))
    print("cbridge: wrappers %s (%d functions skipped, see %s)"
          % ("updated" if changed else "up to date", len(skipped.split("\n")) - 1
             if skipped.strip() else 0,
             os.path.relpath(os.path.join(LIB_DIR, "SKIPPED.txt"), PROJECT_DIR)))
    as_cpp = set(translated) - bridge.c_only()
    associate_in_vscode(as_cpp)
    return copies, as_cpp


def associate_in_vscode(paths):
    """Make VS Code read C files with C++ object syntax as C++.

    It then knows the real classes, so it completes methods and does not underline valid
    code. Entries the user already has are kept, so "c" there switches this off.
    """
    settings = os.path.join(PROJECT_DIR, ".vscode", "settings.json")
    wanted = {"**/" + display_path(p).replace("\\", "/"): "cpp" for p in sorted(paths)
              if p.endswith(".c") and p.startswith(PROJECT_DIR + os.sep)}
    if not wanted or not os.path.isdir(os.path.dirname(settings)):
        return
    data = {}
    if os.path.exists(settings):
        try:
            with open(settings, encoding="utf-8") as f:
                data = json.load(f)
            present = data.setdefault("files.associations", {})
            wanted = {k: v for k, v in wanted.items() if k not in present}
        except (ValueError, AttributeError):  # has comments, so rewriting would lose them
            with open(settings, encoding="utf-8") as f:
                text = f.read()
            if any(pattern not in text for pattern in wanted):
                print('cbridge: for correct highlighting, add to .vscode/settings.json: '
                      '"files.associations": %s' % json.dumps(wanted))
            return
    if wanted:
        data.setdefault("files.associations", {}).update(wanted)
        with open(settings, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.write("\n")
        print("cbridge: VS Code now reads %s as C++ (.vscode/settings.json)"
              % ", ".join(k[3:] for k in wanted))


def display_path(path):
    """The name compiler messages and debuggers show for a file."""
    inside = path.startswith(PROJECT_DIR + os.sep)
    return os.path.relpath(path, PROJECT_DIR) if inside else path


def copy_of(path):
    """Where the translated copy of a project file goes; same folder structure."""
    parts = re.split(r"[\\/:]+", display_path(path))
    return os.path.join(SOURCE_DIR, *[p for p in parts if p])


def c_compiler(translated, as_cpp, headers):
    """Build middleware compiling the project's C files.

    translated: files to compile from their copy; as_cpp: files editors should read as C++.
    """
    header_dirs = list(dict.fromkeys(
        os.path.dirname(copy_of(p)) for p in translated if p.endswith(".h")))

    def compile_c(build_env, node):
        flags = list(build_env.get("CFLAGS", []))
        path = node.srcnode().get_abspath()
        if FOR_EDITOR:
            # an editor only gets the project's include path, not the flags of one file
            build_env.PrependUnique(CPPPATH=[SHIM_DIR], delete_existing=True)
            if path in as_cpp:
                return build_env.Object(node, CFLAGS=["-x", "c++"] + list(
                    build_env.get("CXXFLAGS", [])))
            return build_env.Object(node, CFLAGS=["-I" + SHIM_DIR] + flags)
        flags = ["-I" + SHIM_DIR] + flags
        if path not in translated:
            return build_env.Object(node, CFLAGS=flags)
        # the copy is elsewhere, but includes are relative to the original file
        search = ["-iquote" + os.path.dirname(path)] + ["-I" + d for d in header_dirs]
        target = os.path.splitext(node.get_abspath())[0] + ".c" + build_env.subst("$OBJSUFFIX")
        obj = build_env.Object(target, copy_of(path), CFLAGS=search + flags)
        build_env.Depends(obj, headers)  # SCons does not see those directories
        return obj

    return compile_c


def compile_project_c(translated, as_cpp, headers):
    """Use c_compiler for the project's own C files, also those in lib/."""
    # PlatformIO exports the project's environment as 'projenv'
    envs = [sys.modules["SCons.Script.SConscript"].global_exports["projenv"]]
    lib_dir = os.path.abspath(env.GetProjectConfig().get("platformio", "lib_dir")) + os.sep
    envs += [b.env for b in env.GetLibBuilders() if b is not library and b.path.startswith(lib_dir)]
    for e in envs:
        e.AddBuildMiddleware(c_compiler(translated, as_cpp, headers), "*.c")


class CBridgeLibrary(type(library)):
    """Library whose sources are generated when PlatformIO first asks for them.

    That happens after it has found all libraries and before it looks at any source
    file, so every include path is known and the new files are seen on the first build.
    """

    active = None

    def prepare(self):
        if self.active is None:
            sys.path.insert(0, SCRIPT_DIR)  # here, because SCons resets sys.path after this script
            sources = project_sources()
            self.active = sources is not None
            if self.active:
                translated, as_cpp = generate(sources)
                # with 'lib_ldf_mode = off' PlatformIO does not add the other libraries
                self.env.AppendUnique(CPPPATH=[d for d in include_dirs() if d != LIB_DIR])
                if "-flto" in env.Flatten(env.get("LINKFLAGS", [])):
                    # C only knows the size of C++ objects; the linker reports the difference
                    self.env.Append(LINKFLAGS=["-Wno-lto-type-mismatch"])
                compile_project_c(translated, as_cpp, [
                    copy_of(p) if p in translated else p
                    for p in sources.texts if p.endswith(".h")])
        return self.active

    def __contains__(self, path):
        return super().__contains__(path) or self.is_common_builder(LIB_DIR, path)

    @property
    def src_dir(self):
        return LIB_DIR

    @property
    def src_filter(self):
        return ["+<*>"] if self.prepare() else ["-<*>"]

    def get_include_dirs(self):
        return [LIB_DIR] if self.prepare() else []


library.__class__ = CBridgeLibrary
