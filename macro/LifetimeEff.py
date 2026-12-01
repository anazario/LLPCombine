#!/usr/bin/env python3
"""
LifetimeEff.py
--------------
Signal efficiency vs ctau for each SR channel, from BFI JSON(s) (bfi.py, or bf.py --dump-bfi).

Two plots per mass point:

  ..._eff.pdf     efficiency x acceptance: the channel's signal yield / the events produced (sigma x lumi),
                  plus the sum over all SR channels.  The denominator comes from the <name>.signorm.json
                  sidecar bfi.py writes next to each JSON; without it this plot is skipped.
  ..._share.pdf   the channel's share of the summed SR signal yield (the channels add up to 1): the plot this
                  script has always made.

Generated ctau points (the sample's own lifetime) get filled markers, reweighted ones open markers (that also
comes from the sidecar).  A ..._eff.json next to the plots holds the numbers, and ..._<masses>.root the same
plots as ROOT canvases (c_eff, c_share) plus each graph on its own (g_eff_<channel>, g_eff_total,
g_share_<channel>): written when PyROOT imports (--no-root to skip), else only a warning.

Inputs: the BFI JSONs of a ctau scan (one per ctau) and/or one JSON holding several generated lifetimes (e.g. the
T5Zg 0.1/20/300 cm samples).  The same (signal, ctau) in two files stops the script: summing them would double
count.  Sidecars (*.signorm.json) given as inputs are skipped, so a glob of the directory works.

    python3 macro/LifetimeEff.py --json runs/<name>/bfi/*.json -o plots/
    python3 macro/LifetimeEff.py --json T5Zg_Z50G50.json -m 1800 1750 1700 -o plots/

The old form still works: --mGl/--mN2/--mN1 without --json reads ../json/<Little|Big>Guy_..._Z50G50.json and its
_Ctau* scan files, as before.
"""

import argparse
import glob
import json
import math
import os
import re
import sys
from collections import OrderedDict

import numpy as np
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt          # noqa: E402
from matplotlib.lines import Line2D      # noqa: E402
import mplhep as hep                     # noqa: E402

COLORS = {
    "Ch1": "purple",
    "Ch2": "purple",
    "SVonly_SR": "purple",
    "Ch3": "darkviolet",
    "Ch4": "darkviolet",
    "Ch5": "olive",
    "Ch6": "limegreen",
    "Ch7": "forestgreen",
    "Ch8": "darkgreen",
    "DelPho_NotBHLateSR": "darkgreen",
    "Ch9": "greenyellow",
    "Ch10": "greenyellow",
    "Ch11": "mediumseagreen",
    "Ch12": "mediumseagreen",
    "Eq2Pho_TightIsoSR": "mediumseagreen",
    "Ch16": "palevioletred",
    "MixDel_NotBHLateSR": "palevioletred",
    "MixPrompt_SR": "deeppink",
}
# channels not in COLORS (new bins) get these, in order, instead of stopping the script
FALLBACK_COLORS = ["tab:blue", "tab:orange", "tab:red", "tab:brown", "tab:cyan", "tab:gray", "goldenrod", "navy",
                   "teal", "salmon"]

SIGNAL_MODES = ("gogoGZ", "gogoHH", "gogoQQ", "gogoG", "gogoZ", "sqsqG", "sqsqZ", "sqsqGZ")
# bin / process suffixes of a run or year split (bfi.RUNYR_MAP)
SPLIT_TOKENS = {"Run2", "Run3", "16", "17", "18", "22", "23", "24", "25", "26"}
NORM_SUFFIX = ".signorm.json"
NORM_VERSION = 1            # bfi.SIGNAL_NORM_VERSION this script understands
RAW_CHECK_TOL = 0.02        # generated points: |weighted eff / (raw count / nTotEvts) - 1| above this is reported


def parse_signal(proc):
    """'gogoGZ_1800_1750_1700_0p1[_22]' -> ('gogoGZ', (1800, 1750, 1700), 0.1); None for any other process.
    The ctau token is bfi.ctau_to_tag's (0p1) or BFI.x's reweighted name (7.5)."""
    t = proc.split("_")
    if len(t) not in (5, 6) or t[0] not in SIGNAL_MODES or not all(x.isdigit() for x in t[1:4]):
        return None
    if not re.match(r"^\d+([p.]\d+)?$", t[4]) or (len(t) == 6 and t[5] not in SPLIT_TOKENS):
        return None
    return t[0], tuple(int(x) for x in t[1:4]), float(t[4].replace("p", "."))


def ctau_label(ctau):
    return str(int(ctau)) if ctau == math.floor(ctau) else ("%g" % ctau)


def is_compressed(masses):
    return masses[0] - masses[1] <= 100 and masses[1] - masses[2] <= 100


def channel_of(bin_name, compressed):
    """(channel key, legend label) of an SR bin, as this script has always grouped them: the ChN prefix, else the
    name without its 2-digit RISR bin index; a run/year split suffix (_Run2, _22) is dropped first."""
    pos = bin_name.rfind("_")
    if pos != -1 and bin_name[pos + 1:] in SPLIT_TOKENS:
        bin_name = bin_name[:pos]
    m = re.match(r"Ch\d+", bin_name)
    if m:
        key = m.group(0)
        label = bin_name[len(key):-2]
    else:
        label = key = bin_name[:-2]
    if "Bin" in label:
        label = label[:label.find("Bin")]
    if not compressed and "SR" in label:
        label = label[label.find("SR") + 2:]
    return key, label or key


def norm_path(json_path):
    return (json_path[:-5] if json_path.endswith(".json") else json_path) + NORM_SUFFIX


def load_norms(json_path):
    """{(mode, masses, ctau): sidecar entry (+ 'br_reweighted')} of a BFI JSON, or None without a sidecar."""
    p = norm_path(json_path)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        d = json.load(f)
    if d.get("version", 0) > NORM_VERSION:
        print("WARNING: %s has sidecar version %s, newer than this script's %d" % (p, d.get("version"), NORM_VERSION),
              file=sys.stderr)
    out = {}
    for name, entry in d.get("signals", {}).items():
        sig = parse_signal(name)
        if sig is not None:
            entry = dict(entry, br_reweighted=bool(d.get("br_reweighted")))
            out[sig] = entry
    return out


def load_points(paths, masses_wanted=None, mode_wanted=None):
    """{(mode, masses): {ctau: point}} summed over the SR bins of every input.  A point:
    {file, norm (sidecar entry or None), has_sidecar, chans: {key: {label, w, err2, n}}}."""
    data = OrderedDict()
    for path in paths:
        if path.endswith(NORM_SUFFIX):
            continue
        with open(path) as f:
            bfi = json.load(f)
        norms = load_norms(path)
        if norms is None:
            print("WARNING: no %s next to %s: no efficiency plot (re-make the JSON with the current bfi.py)"
                  % (NORM_SUFFIX, path), file=sys.stderr)
        for bin_name, procs in bfi.items():
            if "SR" not in bin_name:
                continue
            for proc, val in procs.items():
                sig = parse_signal(proc)
                if sig is None:
                    continue
                mode, masses, ctau = sig
                if (mode_wanted and mode != mode_wanted) or (masses_wanted and masses not in masses_wanted):
                    continue
                pts = data.setdefault((mode, masses), OrderedDict())
                pt = pts.get(ctau)
                if pt is None:
                    pt = pts[ctau] = {"file": path, "chans": OrderedDict(), "has_sidecar": norms is not None,
                                      "norm": norms.get(sig) if norms else None}
                elif pt["file"] != path:
                    sys.exit("ERROR: %s_%d_%d_%d at ctau %s is in both %s and %s: summing them would double count. "
                             "Give each ctau once." % ((mode,) + masses + (ctau_label(ctau), pt["file"], path)))
                key, label = channel_of(bin_name, is_compressed(masses))
                c = pt["chans"].setdefault(key, {"label": label, "w": 0., "err2": 0., "n": 0})
                c["n"] += val[0]
                c["w"] += val[1]
                c["err2"] += val[2] ** 2
    return data


def summarize(points):
    """Per ctau: shares, efficiencies and the raw-count check.  Returns (ordered channels {key: label}, rows)."""
    chans = OrderedDict()
    for ctau in sorted(points):
        for key, c in points[ctau]["chans"].items():
            chans.setdefault(key, c["label"])
    rows = []
    for ctau in sorted(points):
        pt = points[ctau]
        norm = pt["norm"] or {}
        produced = norm.get("produced")
        tot_w = sum(c["w"] for c in pt["chans"].values())
        tot_err = math.sqrt(sum(c["err2"] for c in pt["chans"].values()))
        tot_n = sum(c["n"] for c in pt["chans"].values())
        row = OrderedDict([("ctau", ctau), ("file", pt["file"]),
                           ("generated", None if not norm else not norm.get("lifetime_reweighted")),
                           ("source_ctau", norm.get("source_ctau")), ("produced", produced),
                           ("sr_yield", tot_w), ("channels", OrderedDict())])
        for key in chans:
            c = pt["chans"].get(key, {"w": 0., "err2": 0., "n": 0})
            ch = OrderedDict([("label", chans[key]), ("yield", c["w"]), ("yield_err", math.sqrt(c["err2"])),
                              ("raw_count", c["n"]), ("share", c["w"] / tot_w if tot_w > 0 else 0.)])
            if produced:
                ch["eff"], ch["eff_err"] = c["w"] / produced, math.sqrt(c["err2"]) / produced
            row["channels"][key] = ch
        if produced:
            row["eff_total"], row["eff_total_err"] = tot_w / produced, tot_err / produced
            ntot = norm.get("nTotEvts")
            # a generated point without BR reweighting has one weight per sample: raw count / nTotEvts must agree
            if row["generated"] and not norm.get("br_reweighted") and ntot:
                raw = tot_n / ntot
                row["raw_check"] = OrderedDict([("raw_eff", raw), ("ok", raw > 0 and abs(row["eff_total"] / raw - 1)
                                                                       <= RAW_CHECK_TOL or (raw == 0 and tot_w == 0))])
        rows.append(row)
    return chans, rows


def mass_label(mode, masses):
    parent = r"\tilde{q}" if mode.startswith("sqsq") else r"\tilde{g}"
    return (r"$m_{%s}=$%d GeV, $m_{\chi^0_2}=$%d GeV, $m_{\chi^0_1}=$%d GeV" % ((parent,) + masses))


def draw(chans, rows, mode, masses, kind, out_path, extra_text=None):
    """kind 'eff' (log y, error bars, total) or 'share' (the original plot)."""
    hep.style.use("CMS")
    fig, ax = plt.subplots(figsize=(10, 8))
    hep.cms.label("Preliminary", data=False, lumi=None, com=13.6, ax=ax)
    x = np.array([r["ctau"] for r in rows])
    gen = [r["generated"] for r in rows]
    fallback = iter(FALLBACK_COLORS * 3)
    ys_all = []

    def series(y, color, label, yerr=None, style="solid"):
        if yerr is not None:
            ax.errorbar(x, y, yerr=yerr, color=color, linestyle=style, marker="", label=label, capsize=0)
        else:
            ax.plot(x, y, color=color, linestyle=style, label=label)
        for xi, yi, g in zip(x, y, gen):     # filled = generated sample (or unknown), open = reweighted
            ax.plot([xi], [yi], marker="o", color=color, markerfacecolor="white" if g is False else color,
                    linestyle="none")
        ys_all.extend(v for v in y if v > 0)

    for key, label in chans.items():
        color = COLORS.get(key) or next(fallback)
        if kind == "eff":
            series([r["channels"][key]["eff"] for r in rows], color, label,
                   yerr=[r["channels"][key]["eff_err"] for r in rows])
        else:
            series([r["channels"][key]["share"] for r in rows], color, label)
    handles, labels = ax.get_legend_handles_labels()
    if kind == "eff":
        series([r["eff_total"] for r in rows], "black", "All SRs", yerr=[r["eff_total_err"] for r in rows],
               style="dashed")
        handles, labels = ax.get_legend_handles_labels()
    if any(g is False for g in gen):
        handles += [Line2D([], [], marker="o", color="black", linestyle="none"),
                    Line2D([], [], marker="o", color="black", markerfacecolor="white", linestyle="none")]
        labels += ["generated sample", "reweighted"]

    ax.set_xlabel(r"$c\tau$ (cm)")
    ax.set_xscale("log")
    if kind == "eff":
        ax.set_ylabel(r"efficiency $\times$ acceptance")
        if ys_all:
            ax.set_yscale("log")
            # data in the lower ~55% of the (log) axis: the legend and the text under it take the top
            lo, hi = math.log10(min(ys_all) / 3.), math.log10(max(ys_all) * 1.5)
            ax.set_ylim(10 ** lo, 10 ** (lo + (hi - lo) / 0.55))
    else:
        ax.set_ylabel("fraction of SR signal yield")
        ax.set_ylim(-0.1, 1.1)
    leg = ax.legend(handles, labels, ncol=2, fontsize=15, loc=2 if is_compressed(masses) else "best")

    # the mass point (and what is drawn) under the legend, as this script always placed it
    fig.canvas.draw()
    bbox = leg.get_frame().get_window_extent()
    tx, ty = ax.transAxes.inverted().transform((bbox.x0, bbox.y0))
    ty -= 0.05
    ax.text(tx, ty, mass_label(mode, masses), fontsize=15, transform=ax.transAxes)
    ax.text(tx, ty - 0.05, "Signal efficiency, SR channels" if kind == "eff" else "SR Breakdown", fontsize=15,
            transform=ax.transAxes)
    if extra_text:
        ax.text(tx, ty - 0.10, extra_text, fontsize=15, transform=ax.transAxes)
    fig.savefig(out_path)
    plt.close(fig)
    print("saved to", out_path)


def root_mass_label(mode, masses):
    parent = "#tilde{q}" if mode.startswith("sqsq") else "#tilde{g}"
    return ("m_{%s} = %d GeV, m_{#tilde{#chi}^{0}_{2}} = %d GeV, m_{#tilde{#chi}^{0}_{1}} = %d GeV"
            % ((parent,) + masses))


def write_root(chans, rows, mode, masses, out_path, extra_text=None):
    """The same plots as ROOT canvases (c_eff, c_share) plus every graph on its own (g_eff_<channel>,
    g_eff_total, g_share_<channel>), in out_path.  Needs PyROOT; without it a warning, and the PDFs are kept.
    Returns True when the file was written."""
    try:
        import ROOT
    except Exception as e:      # ImportError, or a broken ROOT install
        print("WARNING: no PyROOT (%s): %s not written; the PDFs and the .json are" % (e, out_path),
              file=sys.stderr)
        return False
    from matplotlib.colors import to_hex
    ROOT.gROOT.SetBatch(True)
    ROOT.gStyle.SetOptStat(0)
    ROOT.gStyle.SetOptTitle(0)
    ROOT.TH1.AddDirectory(False)
    keep = []                   # PyROOT must not delete what the canvases still draw
    x = [r["ctau"] for r in rows]
    gen = [r["generated"] for r in rows]
    has_eff = bool(rows) and all("eff_total" in r for r in rows)

    # colours: the nearest of ROOT's colour-wheel colours (kRed+2, kViolet-1, ...), which every ROOT session
    # defines.  A colour made with TColor::GetColor gets an index of its own that the canvas does not store, so
    # the file read back elsewhere would draw it black.
    wheel = {}
    for base in (ROOT.kGray, ROOT.kRed, ROOT.kPink, ROOT.kMagenta, ROOT.kViolet, ROOT.kBlue, ROOT.kAzure, ROOT.kCyan,
                 ROOT.kTeal, ROOT.kGreen, ROOT.kSpring, ROOT.kYellow, ROOT.kOrange):
        for off in range(-10, 5):
            col = ROOT.gROOT.GetColor(base + off)
            if col:
                wheel[base + off] = (col.GetRed(), col.GetGreen(), col.GetBlue())

    def color_of(key, fallback):
        h = to_hex(COLORS.get(key) or next(fallback))
        rgb = tuple(int(h[i:i + 2], 16) / 255. for i in (1, 3, 5))
        return min(wheel, key=lambda i: sum((a - b) ** 2 for a, b in zip(wheel[i], rgb)))

    def graph(name, ys, errs=None, positive=False):
        pts = [(xi, yi, ei) for xi, yi, ei in zip(x, ys, errs or [0.] * len(ys)) if yi > 0 or not positive]
        g = ROOT.TGraphErrors(len(pts))
        for i, (xi, yi, ei) in enumerate(pts):
            g.SetPoint(i, xi, yi)
            g.SetPointError(i, 0., ei)
        g.SetName(name)
        keep.append(g)
        return g

    def markers(name, ys, col, generated, positive):
        """The generated (filled) or reweighted (open) points of one series, as their own graph."""
        pts = [(xi, yi) for xi, yi, g in zip(x, ys, gen) if (g is not False) == generated and (yi > 0 or not positive)]
        g = ROOT.TGraph(len(pts))
        for i, (xi, yi) in enumerate(pts):
            g.SetPoint(i, xi, yi)
        g.SetName(name)
        g.SetMarkerStyle(20 if generated else 24)
        g.SetMarkerColor(col)
        g.SetMarkerSize(1.1)
        keep.append(g)
        return g if len(pts) else None

    def canvas(kind):
        log_y = kind == "eff"
        c = ROOT.TCanvas("c_" + kind, "lifetimeEff %s" % kind, 800, 700)
        c.SetLeftMargin(0.14)
        c.SetRightMargin(0.04)
        c.SetLogx()
        c.SetLogy(log_y)
        mg = ROOT.TMultiGraph("mg_" + kind, "")
        keep.append(mg)
        leg = ROOT.TLegend(0.17, 0.66, 0.93, 0.88)
        leg.SetNColumns(2)
        leg.SetBorderSize(0)
        leg.SetFillStyle(0)
        leg.SetTextSize(0.028)
        keep.append(leg)
        fallback = iter(FALLBACK_COLORS * 3)
        series = []                       # (name, values, errors, colour, label, line style)
        for key, label in chans.items():
            col = color_of(key, fallback)
            if kind == "eff":
                series.append(("g_eff_" + key, [r["channels"][key]["eff"] for r in rows],
                               [r["channels"][key]["eff_err"] for r in rows], col, label, 1))
            else:
                series.append(("g_share_" + key, [r["channels"][key]["share"] for r in rows], None, col, label, 1))
        if kind == "eff":
            series.append(("g_eff_total", [r["eff_total"] for r in rows], [r["eff_total_err"] for r in rows],
                           ROOT.kBlack, "All SRs", 2))
        ys_all = []
        graphs = []
        for name, ys, errs, col, label, style in series:
            g = graph(name, ys, errs, positive=log_y)
            g.SetLineColor(col)
            g.SetLineStyle(style)
            g.SetLineWidth(2)
            g.SetMarkerColor(col)
            g.SetTitle(label)
            mg.Add(g, "L")
            for generated in (True, False):
                m = markers(name + ("_generated" if generated else "_reweighted"), ys, col, generated, log_y)
                if m is not None:
                    mg.Add(m, "P")
            leg.AddEntry(g, label, "l")
            ys_all.extend(v for v in ys if v > 0)
            graphs.append(g)
        if any(g is False for g in gen):
            for style, text in ((20, "generated sample"), (24, "reweighted")):
                d = ROOT.TGraph(1)
                d.SetMarkerStyle(style)
                d.SetMarkerColor(ROOT.kBlack)
                keep.append(d)
                leg.AddEntry(d, text, "p")
        mg.Draw("A")
        mg.GetXaxis().SetTitle("c#tau [cm]")
        mg.GetXaxis().SetLimits(min(x) / 1.5, max(x) * 1.5)
        mg.GetYaxis().SetTitle("efficiency #times acceptance" if kind == "eff" else "fraction of SR signal yield")
        mg.GetYaxis().SetTitleOffset(1.3)
        if log_y and ys_all:      # data in the lower ~55%, as in the PDF
            lo, hi = math.log10(min(ys_all) / 3.), math.log10(max(ys_all) * 1.5)
            mg.SetMinimum(10 ** lo)
            mg.SetMaximum(10 ** (lo + (hi - lo) / 0.55))
        elif not log_y:
            mg.SetMinimum(-0.1)
            mg.SetMaximum(1.8)        # legend and text above the shares (which reach 1)
        leg.Draw()
        tex = ROOT.TLatex()
        tex.SetNDC()
        keep.append(tex)
        tex.SetTextSize(0.045)
        tex.DrawLatex(0.14, 0.915, "#bf{CMS} #it{Simulation Preliminary}")
        tex.SetTextSize(0.035)
        tex.SetTextAlign(31)
        tex.DrawLatex(0.96, 0.915, "13.6 TeV")
        tex.SetTextAlign(11)
        tex.SetTextSize(0.028)
        tex.DrawLatex(0.18, 0.62, root_mass_label(mode, masses))
        tex.DrawLatex(0.18, 0.58, "Signal efficiency, SR channels" if kind == "eff" else "SR Breakdown")
        if extra_text:
            tex.DrawLatex(0.18, 0.54, extra_text)
        c.Update()
        return c, graphs

    f = ROOT.TFile.Open(out_path, "RECREATE")
    if not f or f.IsZombie():
        print("WARNING: cannot write %s" % out_path, file=sys.stderr)
        return False
    for kind in (["eff"] if has_eff else []) + ["share"]:
        c, graphs = canvas(kind)
        f.cd()
        c.Write()
        for g in graphs:
            g.Write()
        c.Close()
    f.Close()
    print("saved to", out_path)
    return True


def legacy_inputs(masses):
    """The JSONs this script read before --json existed (relative to the working directory, as then)."""
    jsonname = ("../json/LittleGuy_Compressed_FullRegions" if is_compressed(masses)
                else "../json/BigGuy_NonCompressed_FullRegions")
    return glob.glob("%s_Ctau*_Z50G50.json" % jsonname) + ["%s_Z50G50.json" % jsonname]


def build_parser():
    p = argparse.ArgumentParser(description="Signal efficiency vs ctau per SR channel, from BFI JSON(s).",
                                formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    p.add_argument("--json", nargs="+", default=None, metavar="JSON",
                   help="BFI JSON(s): a ctau scan's files and/or one with several generated lifetimes "
                        "(*.signorm.json sidecars among them are skipped)")
    p.add_argument("-m", "--mass-point", nargs=3, type=int, action="append", metavar=("mGl", "mN2", "mN1"),
                   help="only this mass point; repeatable (default: every mass point in the inputs)")
    p.add_argument("--mGl", help="(old form) parent sparticle mass, with --mN2 and --mN1")
    p.add_argument("--mN2", help="(old form) N2 mass")
    p.add_argument("--mN1", help="(old form) N1 mass")
    p.add_argument("-s", "--signal", default=None, choices=SIGNAL_MODES, help="only this signal process")
    p.add_argument("-o", "--outdir", default=".", help="where the plots and the numbers go (default: .)")
    p.add_argument("-e", "--extra", default=None, help="extra label in the output file names")
    p.add_argument("--text", default=None, help="extra text on the plots")
    p.add_argument("--no-root", action="store_true",
                   help="do not write the .root file with the canvases (written by default when PyROOT imports)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    masses_wanted = [tuple(m) for m in args.mass_point or []]
    old = [args.mGl, args.mN2, args.mN1]
    if any(old):
        if not all(old):
            sys.exit("ERROR: give --mGl, --mN2 and --mN1 together")
        masses_wanted.append(tuple(int(float(v)) for v in old))
    paths = args.json
    if not paths:
        if len(masses_wanted) != 1:
            sys.exit("ERROR: give --json, or one mass point (--mGl/--mN2/--mN1) to read the default ../json files")
        paths = legacy_inputs(masses_wanted[0])
    missing = [p for p in paths if not os.path.exists(p)]
    if missing:
        sys.exit("ERROR: no such file: %s" % ", ".join(missing))

    data = load_points(paths, masses_wanted or None, args.signal)
    if not data:
        sys.exit("ERROR: no signal process%s in the SR bins of %d file(s)"
                 % (" for the requested mass point(s)" if masses_wanted else "", len(paths)))
    os.makedirs(args.outdir, exist_ok=True)
    mismatch = False
    for (mode, masses), points in data.items():
        base = os.path.join(args.outdir, "lifetimeEff_%s_mGl-%d_mN2-%d_mN1-%d%s"
                            % ((mode,) + masses + ("_" + args.extra if args.extra else "",)))
        chans, rows = summarize(points)
        print("\n%s %d/%d/%d: %d ctau point(s)" % ((mode,) + masses + (len(rows),)))
        for r in rows:
            kind = {None: "?", True: "generated", False: "reweighted"}[r["generated"]]
            line = "  ctau %-6s %-10s" % (ctau_label(r["ctau"]), kind)
            if "eff_total" in r:
                line += "  eff(all SRs) = %.4g +- %.2g" % (r["eff_total"], r["eff_total_err"])
            chk = r.get("raw_check")
            if chk:
                line += "  raw count/nTotEvts = %.4g %s" % (chk["raw_eff"], "ok" if chk["ok"] else "MISMATCH")
                mismatch = mismatch or not chk["ok"]
            print(line)
        draw(chans, rows, mode, masses, "share", base + "_share.pdf", args.text)
        if rows and all("eff_total" in r for r in rows):
            draw(chans, rows, mode, masses, "eff", base + "_eff.pdf", args.text)
        else:
            print("  no efficiency plot: the events produced are unknown for some ctau point(s) (missing "
                  "%s or cross section)" % NORM_SUFFIX)
        with open(base + "_eff.json", "w") as f:
            json.dump(OrderedDict([("signal", mode), ("masses", list(masses)), ("points", rows)]), f, indent=2)
        print("saved to", base + "_eff.json")
        # last: a broken ROOT install can abort the process in `import ROOT`, which no except catches
        if not args.no_root:
            write_root(chans, rows, mode, masses, base + ".root", args.text)
    if mismatch:      # a warning, not a failure: the plots are made either way
        print("\nWARNING: for a generated point the weighted efficiency differs from raw count / nTotEvts by more "
              "than %g%%.  Possible causes: events with none of Evt_isZZ/GZ/GG (weight 0 in BFI, but counted), "
              "weights that are not one per sample (e.g. year keys with different files), or a wrong "
              "sCrossSection/nTotEvts in the sample" % (100 * RAW_CHECK_TOL), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
