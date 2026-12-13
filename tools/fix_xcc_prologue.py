#!/usr/bin/env python3
"""Reserve xcc's IX stack frame before the prologue stores into it.

xcc (2.3.2 to at least 2.12.0) emits this prologue for functions that keep
register arguments in an IX frame:

    push ix              ; or call __sdcc_enter_ix, which does the same
    ld   ix,#0
    add  ix,sp
    ld   -2(ix),l        ; stores below SP: the frame is not reserved yet
    ...
    ld   hl,#-FRAME
    add  hl,sp
    ld   sp,hl

An interrupt taken between the stores and `ld sp,hl` pushes its return
address over the stored arguments. On the Partner the keyboard and serial
interrupts run on the program's stack, so this corrupts PAKET at random:
timer_update once wrote its clock into PAKET's own code through an argument
overwritten with the interrupted PC.

This pass moves the reservation in front of the stores, as `push af` (and
one `dec sp` for an odd size) because HL still holds an argument there.
Any other prologue that stores below SP before reserving the frame fails
the build, so a new xcc code shape cannot slip through unfixed.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


def _insn(pattern: str) -> re.Pattern[str]:
    return re.compile(rf"^\s*{pattern}\s*(?:;.*)?$", re.IGNORECASE)


# The frame pointer is set by `push ix / ld ix,#0 / add ix,sp`, or by the
# runtime helper __sdcc_enter_ix, which does the same.
FRAME_POINTER = _insn(r"(?:add\s+ix\s*,\s*sp|call\s+__sdcc_enter_ix)")
ALLOC = _insn(r"ld\s+hl\s*,\s*#-(\d+)")
ADD_HL_SP = _insn(r"add\s+hl\s*,\s*sp")
LD_SP_HL = _insn(r"ld\s+sp\s*,\s*hl")
SPILL = _insn(r"ld\s+-\d+\s*\(\s*ix\s*\)\s*,\s*[abcdehl]")
REG_MOVE = _insn(r"ld\s+[abcdehl]\s*,\s*[abcdehl]")
EX_DE_HL = _insn(r"ex\s+de\s*,\s*hl")
FRAME_STORE = re.compile(r"^\s*ld\s+-(\d+)\s*\(\s*ix\s*\)\s*,", re.IGNORECASE)
PUSH = _insn(r"push\s+(?:af|bc|de|hl|ix|iy)")
POP = _insn(r"pop\s+(?:af|bc|de|hl|ix|iy)")
DEC_SP = _insn(r"dec\s+sp")
# Lines after which the prologue is over, or SP moves by an unknown amount.
PROLOGUE_END = re.compile(
    r"^\s*(?:[A-Za-z_.$][\w.$]*:|(?:call|rst|ret|reti|retn|jp|jr|djnz)\b"
    r"|ld\s+sp\b|\.)",
    re.IGNORECASE,
)


def is_blank(line: str) -> bool:
    stripped = line.strip()
    return stripped == "" or stripped.startswith(";")


def indent_of(line: str) -> str:
    return line[: len(line) - len(line.lstrip())] or "\t"


def match_late_reservation(
    lines: list[str], start: int
) -> tuple[int, int, int, int] | None:
    """Match argument stores followed by the reservation.

    The stores may be mixed with register moves and balanced `push`/`pop`
    register copies, none of which touch the frame.
    The reservation is `ld hl,#-N / add hl,sp / ld sp,hl`, which xcc may
    wrap in `ex de,hl` pairs to keep HL. Returns the end of the stores, the
    `ld hl` line, N and the line after the reservation.
    """
    j = start
    saw_spill = False
    while j < len(lines):
        if is_blank(lines[j]):
            j += 1
        elif SPILL.match(lines[j]):
            saw_spill = True
            j += 1
        elif REG_MOVE.match(lines[j]):
            j += 1
        elif (
            # `push hl / pop iy` copies an argument and leaves SP as it was.
            PUSH.match(lines[j])
            and j + 1 < len(lines)
            and POP.match(lines[j + 1])
        ):
            j += 2
        else:
            break
    spills_end = j
    wrapped = j < len(lines) and EX_DE_HL.match(lines[j]) is not None
    if wrapped:
        j += 1
    if not saw_spill or j + 2 >= len(lines):
        return None
    alloc = ALLOC.match(lines[j])
    if not (alloc and ADD_HL_SP.match(lines[j + 1]) and LD_SP_HL.match(lines[j + 2])):
        return None
    end = j + 3
    if wrapped:
        # `push af` leaves HL and DE alone, so the pair becomes redundant.
        if end >= len(lines) or not EX_DE_HL.match(lines[end]):
            return None
        end += 1
    return spills_end, j, int(alloc.group(1)), end


def find_unreserved_store(lines: list[str], start: int) -> int | None:
    """Return the line of a frame store below SP in the prologue, if any.

    Right after the frame pointer is set, IX equals SP, so -N(ix) is safe
    only once at least N bytes have been pushed or reserved.
    """
    reserved = 0
    for k in range(start, len(lines)):
        line = lines[k]
        if is_blank(line):
            continue
        store = FRAME_STORE.match(line)
        if store:
            if int(store.group(1)) > reserved:
                return k
            continue
        if PUSH.match(line):
            reserved += 2
        elif POP.match(line):
            reserved -= 2
        elif DEC_SP.match(line):
            reserved += 1
        elif PROLOGUE_END.match(line):
            return None
    return None


def reservation(indent: str, frame: int) -> list[str]:
    lines = [f"{indent}; fix_xcc_prologue: reserve the frame before storing into it\n"]
    lines += [f"{indent}push\taf\n"] * (frame // 2)
    if frame % 2:
        lines.append(f"{indent}dec\tsp\n")
    return lines


def fix_lines(lines: list[str], name: str) -> tuple[list[str], int, list[str]]:
    out: list[str] = []
    errors: list[str] = []
    rewrites = 0
    i = 0

    while i < len(lines):
        out.append(lines[i])
        if not FRAME_POINTER.match(lines[i]):
            i += 1
            continue

        fixable = match_late_reservation(lines, i + 1)
        if fixable is not None:
            spills_end, alloc_line, frame, end = fixable
            out.extend(reservation(indent_of(lines[alloc_line]), frame))
            out.extend(lines[i + 1 : spills_end])
            rewrites += 1
            i = end
            continue

        error = find_unreserved_store(lines, i + 1)
        if error is not None:
            errors.append(
                f"{name}:{error + 1}: frame store below SP, in a prologue "
                f"shape this pass does not know"
            )
        i += 1

    return out, rewrites, errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("input", type=Path, help="xcc -S output")
    parser.add_argument("output", type=Path, help="fixed assembly")
    args = parser.parse_args()

    lines = args.input.read_text().splitlines(keepends=True)
    fixed, rewrites, errors = fix_lines(lines, str(args.input))
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    if errors:
        return 1
    args.output.write_text("".join(fixed))
    if rewrites:
        print(f"{args.input}: reserved {rewrites} frame(s) before their stores")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
