#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gera os gráficos da página de estatísticas (Statistics modal) do ResearchParsa
em resolução de impressão (300 DPI), com rótulos em português do Brasil (pt-BR).

Reproduz EXATAMENTE o que a interface web calcula para a query:

  /?hide_offtopic=1&year_from=2007&year_to=2026&min_page_count=4
  &hide_approved=0&search=&sort_by=&sort_dir=ASC
  &survey_filter=all&tht_filter=all&smt_filter=all&xray_filter=only_false
  &dataset_filter=all&show_pcb=0&show_solder=0&show_pcba=1
  &show_cosmetic=0&show_other_features=0&open_details=rezaei_reproinspect_2024

Pipeline replicado:
  1. Filtros server-side  -> mesma SQL de shared/db.py::fetch_papers()
     (hide_offtopic=1, year 2007..2026, min_page_count=4)
  2. Filtros client-side  -> mesma lógica de web/static/js/core/papers_store.js
     (tri-state: xray=only_false; inclusion: pcba=1; demais: off)
     (open_details não afeta as estatísticas — só abre a linha do paper)
  3. Contagens            -> mesma lógica de stats_core.js::updateCounts(),
     stats_domain.js::collectDomainYearlyData() e stats_generic.js
  4. Renderização         -> matplotlib, 300 DPI, cores idênticas ao Chart.js,
     layout medido (margens auto-ajustadas para não aparar nenhum texto),
     escala tipográfica única, ticks inteiros e números no formato pt-BR.

Adicional (gráfico 13): "Técnicas por ano — CUMULATIVA + EMPILHADA, desde 1980"
  - replica EXATAMENTE o modo Cumulative+Stacked da Statistics modal (web):
    stats_domain.js (dados por ano) + stats_core.js (calculateCumulativeData,
    toggles) + stats_charts.js (reorderDatasetsForStacking,
    cumulativeLegendLabels) + Chart.js 4.5.0 (fill:true ⇒ alvo 'origin':
    cada dataset sombreado até a linha de zero, em ordem de índice → shading
    (quase) opaco, como aparece na aplicação web)
  - mesma query da URL, mas com year_from=1980 ("desde 1980")

Saída: meta/charts_ptbr/*.png  (300 DPI)

Gráficos do esquema 03–13 (Statistics modal, pt-BR):
  03 (técnicas, últimos 3 anos), 04 (características, somente PCBA),
  05 (tipos de publicação por ano), 06, 07, 08 e 13 (técnicas por ano
  cumulativa + empilhada, desde 1980).

FIGURAS DA DISSERTAÇÃO (cap. 3, seção 3.2) — populações conforme o rascunho:
  cap32_journal_conference_stacked_1974 — TODAS as publicações on-topic,
      1974–2026 (sem filtro de páginas/rayos-X/PCBA), cumulativa e empilhada
  cap32_distr_survey_impl_20a           — conjunto 253 (229 primários + 24
      survey), 2007–2026, por ano
  cap32_distr_journal_conference_20a    — conjunto 253, 2007–2026, por ano
  cap32_distr_technique_20a             — apenas primários (229), 2007–2026
  cap32_distr_technique_total_5a        — apenas primários, 2024–2026 (89)
  cap32_distr_feature_total_5a          — apenas primários, 2024–2026 (89),
      somente as 7 classes de defeito de PCBA (o único grupo em escopo)

Ao final imprime uma conferência de todos os números citados no rascunho
(funil 68,874 → 2,853 → 2,107 → 2,070 → 2,007 → 253; tabela 78/15/91 e
79/5/83; 89 recentes; SMT:THT 55:7; nomes de modelo; totais 1974–2026).
"""

import json
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import textwrap
from matplotlib.ticker import FixedLocator, FuncFormatter, MaxNLocator
import colorsys
from matplotlib.lines import Line2D
import numpy as np

# ==============================================================================
# CONFIG / CAMINHOS
# ==============================================================================
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_FILE = PROJECT_ROOT / "data" / "db.sqlite"
OUT_DIR = PROJECT_ROOT / "meta" / "charts_ptbr"

DPI = 300  # resolução de impressão

# Query alvo (mesmos parâmetros da URL)
HIDE_OFFTOPIC = True
YEAR_FROM = 2007
YEAR_TO = 2026
MIN_PAGE_COUNT = 4
HIDE_APPROVED = False          # hide_approved=0
SEARCH = ""                   # search= (vazio)
TRI_STATE = {"survey": "all", "tht": "all", "smt": "all",
             "xray": "only_false", "dataset": "all"}
INCLUSION_ACTIVE = {"pcb": False, "solder": False, "pcba": True,
                    "cosmetic": False, "other_features": False}
OPEN_DETAILS = "rezaei_reproinspect_2024"   # não afeta as estatísticas

# Escala tipográfica única (pt) — um pouco maior que a versão anterior
FS_TITLE = 14
FS_SUB = 9
FS_TICK = 9
FS_AXIS = 10
FS_VALUE = 9
FS_LEGEND = 9

# Grossura de linhas (pt) — versão anterior ficou grossa demais; afinado ~0,5pt
LINE_W = 2.2        # largura da linha (era 1.7; engordou p/ 2.7; agora 2.2)
POINT_AREA = 20.0   # área da bolha (antes 13 ≈ Ø4,1pt; agora ≈ Ø5,1pt)

# ==============================================================================
# PORTE EXATO DAS FUNÇÕES JS (papers_store.js / table_renderer.js)
# ==============================================================================
TEXT_PRESENCE_PATHS = {"features.other"}

def get_path(obj, path):
    """= tableRenderer.getPath / papersStore._getPath"""
    if not obj or not path:
        return None
    cur = obj
    for k in path.split("."):
        if isinstance(cur, dict) and k in cur:
            cur = cur[k]
        else:
            return None
    return cur

def get_bool(obj, path):
    """= tableRenderer.getBool"""
    cur = get_path(obj, path)
    if cur is None:
        return None
    if isinstance(cur, str):
        cur = cur.strip()
        if cur in ("1", "true"):
            return True
        if cur in ("0", "false"):
            return False
        return None
    if cur is True or cur == 1:
        return True
    if cur is False or cur == 0:
        return False
    return None

def field_is_true(classification, certainty, path):
    """= papersStore._fieldIsTrue (⚠️ conflict nunca é true; text-presence = texto não vazio)"""
    cert = (certainty or {}).get(path, "solid") or "solid"
    if cert == "conflict":
        return False
    if path in TEXT_PRESENCE_PATHS:
        val = get_path(classification, path)
        return bool(val is not None and str(val).strip())
    return get_bool(classification, path) is True

# Campos de cada grupo de inclusion (domain_config.yaml)
INCLUSION_FIELDS = {
    "pcb": ["features.tracks", "features.holes", "features.bare_pcb_other"],
    "solder": ["features.solder_insufficient", "features.solder_excess", "features.solder_bridge",
               "features.solder_ball", "features.solder_void", "features.solder_crack", "features.solder_other"],
    "pcba": ["features.missing_component", "features.wrong_component", "features.orientation",
             "features.component_tombstone", "features.component_billboard",
             "features.component_alignment_overhang", "features.component_other"],
    "cosmetic": ["features.cosmetic"],
    "other_features": ["features.other"],
}
TRI_STATE_PATHS = {
    "survey": "is_survey",
    "tht": "is_through_hole",
    "smt": "is_smt",
    "xray": "is_x_ray",
    "dataset": "technique.available_dataset",
}

def paper_matches_filters(paper, state):
    """= papersStore.paperMatchesFilters (isExport=True: aplica ano/páginas/offtopic também no client)"""
    c = paper["classification"] or {}
    cert = paper["main_certainty"] or {}

    # hide_offtopic (espelho client-side do filtro server)
    if state.get("hide_offtopic"):
        iso_cert = cert.get("is_offtopic", "") or ""
        if iso_cert == "solid" and get_bool(c, "is_offtopic") is True:
            return False

    # min page count
    if state.get("min_page_count"):
        pc = paper.get("page_count")
        if pc is not None and pc != "":
            try:
                if int(pc) < state["min_page_count"]:
                    return False
            except (TypeError, ValueError):
                pass

    # year range
    yr = paper.get("year")
    try:
        yr = int(yr)
    except (TypeError, ValueError):
        yr = None
    if state.get("year_from") and yr is not None and yr < state["year_from"]:
        return False
    if state.get("year_to") and yr is not None and yr > state["year_to"]:
        return False

    # search
    if state.get("search"):
        haystack = " ".join(str(paper.get(k) or "") for k in
                            ("id", "title", "authors", "abstract", "keywords",
                             "user_trace", "journal", "doi", "year", "type", "deannualized_conference"))
        if state["search"] not in haystack.lower():
            return False

    # tri-state filters
    for key, st in state["tri_state"].items():
        if st == "all":
            continue
        path = TRI_STATE_PATHS[key]
        certainty = cert.get(path, "solid") or "solid"
        val = get_bool(c, path)
        is_true = (val is True) and (certainty != "conflict")
        if st == "only_true" and not is_true:
            return False
        if st == "only_false" and is_true:
            return False

    # hide approved
    if state.get("hide_approved"):
        v_cert = cert.get("verified", "solid") or "solid"
        v = paper.get("verified")
        if v_cert != "conflict" and v in (1, True, "1", "true"):
            return False

    # inclusion filters (OR entre grupos ativos)
    active_groups = [g for g, on in state["inclusion"].items() if on]
    if active_groups:
        matches_any = False
        for g in active_groups:
            for fpath in INCLUSION_FIELDS.get(g, []):
                if field_is_true(c, cert, fpath):
                    matches_any = True
                    break
            if matches_any:
                break
        if not matches_any:
            return False

    return True

# ==============================================================================
# LEITURA DO BANCO (mesma SQL de shared/db.py::fetch_papers)
# ==============================================================================
def fetch_papers(conn, year_from=YEAR_FROM, year_to=YEAR_TO, min_page_count=MIN_PAGE_COUNT):
    conn.row_factory = sqlite3.Row
    base = "SELECT p.* FROM papers p"
    conditions = []
    params = []
    if HIDE_OFFTOPIC:
        conditions.append(
            """NOT (
                    LOWER(COALESCE(CAST(json_extract(p.classification, '$.is_offtopic') AS TEXT), '0')) IN ('1', 'true')
                    AND COALESCE(CAST(json_extract(p.main_certainty, '$.is_offtopic') AS TEXT), '') = 'solid')
                """)
    if year_from is not None:
        conditions.append("p.year >= ?"); params.append(int(year_from))
    if year_to is not None:
        conditions.append("p.year <= ?"); params.append(int(year_to))
    if min_page_count is not None:
        conditions.append("(p.page_count IS NULL OR p.page_count = '' OR CAST(p.page_count AS INTEGER) >= ?)")
        params.append(int(min_page_count))
    query = base
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY (p.user_trace IS NULL OR p.user_trace = '') ASC"
    papers = []
    for row in conn.execute(query, params):
        p = dict(row)
        for key in ("classification", "main_certainty"):
            raw = p.get(key)
            try:
                p[key] = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                p[key] = {}
        papers.append(p)
    return papers

# ==============================================================================
# CONTAGENS (mesma lógica de stats_core.js::updateCounts + stats_domain.js)
# ==============================================================================
TECHNIQUE_FIELDS = ["technique.classic_cv_based", "technique.ml_traditional", "technique.dl_cnn_classifier",
                    "technique.dl_cnn_detector", "technique.dl_rcnn_detector", "technique.dl_transformer",
                    "technique.dl_other", "technique.hybrid"]
FEATURE_FIELDS = ["features.tracks", "features.holes", "features.bare_pcb_other",
                 "features.solder_insufficient", "features.solder_excess", "features.solder_bridge",
                 "features.solder_ball", "features.solder_void", "features.solder_crack", "features.solder_other",
                 "features.missing_component", "features.wrong_component", "features.orientation",
                 "features.component_tombstone", "features.component_billboard",
                 "features.component_alignment_overhang", "features.component_other",
                 "features.cosmetic", "features.other"]
FEATURE_FIELD_INDEX = {f: i for i, f in enumerate(FEATURE_FIELDS)}

PUB_TYPE_MAP = {"article": "Journal", "inproceedings": "Conference", "proceedings": "Conference",
                "conference": "Conference", "techreport": "Report", "book": "Book",
                "mastersthesis": "Thesis", "phdthesis": "Thesis"}
PUB_TYPE_PT = {"Journal": "Periódico", "Conference": "Conferência", "Report": "Relatório",
               "Book": "Livro", "Thesis": "Tese", "Other": "Outro"}

def map_pub_type(t):
    if not t:
        return "Other"
    return PUB_TYPE_MAP.get(str(t).lower().strip(), str(t).lower().strip())

def parse_int_like(val):
    """Emula JS parseInt(val, 10)"""
    if val is None:
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return int(val)
    m = re.match(r"\s*[+-]?(\d+)", str(val))
    if not m:
        return None
    s = m.group(0)
    return int(s) if not s.startswith("+") else int(s)

def compute_stats(papers):
    counts = {p: 0 for p in list(TRI_STATE_PATHS.values()) + FEATURE_FIELDS + TECHNIQUE_FIELDS}
    yearly_survey_impl = {}
    yearly_pub_types = {}
    yearly_techniques = {}
    yearly_features = {}
    relevance_hist = [0] * 11
    estscore_hist = [0] * 11

    for p in papers:
        c = p["classification"] or {}
        mc = p["main_certainty"] or {}

        for path in TRI_STATE_PATHS.values():
            if field_is_true(c, mc, path):
                counts[path] += 1
        for f in FEATURE_FIELDS:
            if field_is_true(c, mc, f):
                counts[f] += 1
        for f in TECHNIQUE_FIELDS:
            if field_is_true(c, mc, f):
                counts[f] += 1

        rel = parse_int_like(get_path(c, "relevance"))
        if rel is not None and 0 <= rel <= 10:
            relevance_hist[rel] += 1
        est = parse_int_like(get_path(c, "estimated_score"))
        if est is not None and 0 <= est <= 10:
            estscore_hist[est] += 1

        yr = p.get("year")
        try:
            yr = int(yr)
        except (TypeError, ValueError):
            yr = None
        if yr is not None:
            ys = yearly_survey_impl.setdefault(yr, {"surveys": 0, "impl": 0})
            ys["surveys" if field_is_true(c, mc, "is_survey") else "impl"] += 1
            ypt = yearly_pub_types.setdefault(yr, {})
            raw_type = (p.get("type") or "")
            if str(raw_type).strip():
                mt = map_pub_type(raw_type)
                ypt[mt] = ypt.get(mt, 0) + 1
            yt = yearly_techniques.setdefault(yr, {f: 0 for f in TECHNIQUE_FIELDS})
            for f in TECHNIQUE_FIELDS:
                if field_is_true(c, mc, f):
                    yt[f] += 1
            yf = yearly_features.setdefault(yr, {f: 0 for f in FEATURE_FIELDS})
            for f in FEATURE_FIELDS:
                if field_is_true(c, mc, f):
                    yf[f] += 1

    return {
        "counts": counts,
        "survey_impl": yearly_survey_impl,
        "pub_types": yearly_pub_types,
        "techniques": yearly_techniques,
        "features": yearly_features,
        "relevance_hist": relevance_hist,
        "estscore_hist": estscore_hist,
    }

# ==============================================================================
# CORES (idênticas às do Chart.js: stats_domain.js / stats_generic.js)
# ==============================================================================
def hsl(h, s, l, a=1.0):
    r, g, b = colorsys.hls_to_rgb(h / 360.0, l / 100.0, s / 100.0)
    return (r, g, b, a)

def opaque(c):
    """(r, g, b, a) -> a mesma cor totalmente opaca (alpha=1.0)."""
    return (c[0], c[1], c[2], 1.0)

TECH_COLORS = [hsl(347, 60, 69, .95), hsl(204, 62, 57, .95), hsl(52, 80, 47, .95), hsl(180, 32, 52, .95),
               hsl(260, 60, 66, .95), hsl(25, 70, 63, .95), hsl(0, 0, 68, .95), hsl(96, 66, 49, .95)]
TECH_EDGE = [hsl(347, 70, 39, .75), hsl(204, 82, 28, .75), hsl(42, 100, 28, .75), hsl(180, 48, 28, .75),
             hsl(260, 100, 40, .75), hsl(30, 100, 33, .75), hsl(0, 0, 38, .75), hsl(147, 48, 38, .75)]
FEAT_COLORS = ([hsl(130, 27, 60, .95)] * 3 + [hsl(0, 0, 68, .95)] * 7 + [hsl(347, 70, 72, .95)] * 7
               + [hsl(204, 88, 70, .95)] + [hsl(284, 88, 70, .95)])
FEAT_EDGE = ([hsl(144, 83, 28, .75)] * 3 + [hsl(0, 0, 38, .75)] * 7 + [hsl(347, 70, 39, .75)] * 7
             + [hsl(219, 100, 40, .75)] + [hsl(284, 82, 47, .75)])
SURVEY_LINE, SURVEY_FILL = hsl(204, 42, 37, 1.0), hsl(204, 42, 67, .95)
PRIMARY_LINE, PRIMARY_FILL = hsl(38, 70, 49, 1.0), hsl(42, 50, 69, .95)
SMT_COLOR, THT_COLOR = hsl(180, 32, 52, .95), hsl(260, 60, 66, .95)
# Veículos de publicação (jornal/conferência) — mesmos matizes da fig. antiga
JOURNAL_LINE, JOURNAL_FILL = hsl(347, 60, 45, 1.0), hsl(347, 45, 80, .95)
CONF_LINE, CONF_FILL = hsl(130, 45, 40, 1.0), hsl(130, 35, 72, .95)
ONTOPIC_COLOR, OFFTOPIC_COLOR = hsl(96, 66, 49, .95), hsl(347, 60, 69, .95)
REL_FILL, REL_EDGE = hsl(204, 62, 57, .95), hsl(204, 82, 28, .75)
EST_FILL, EST_EDGE = hsl(52, 80, 47, .95), hsl(42, 100, 28, .75)
def pubtype_color(i):
    hue = (i * 137.508) % 360
    return hsl(hue, 30, 65, .85)
def pubtype_line(i):
    hue = (i * 137.508) % 360
    return hsl(hue, 40, 40, 1.0)

# ==============================================================================
# RÓTULOS pt-BR
# ==============================================================================
TECH_LABELS_PT = {
    "technique.classic_cv_based": "Visão computacional clássica",
    "technique.ml_traditional": "ML tradicional",
    "technique.dl_cnn_classifier": "Classificador CNN",
    "technique.dl_cnn_detector": "Detector CNN",
    "technique.dl_rcnn_detector": "Detector R-CNN",
    "technique.dl_transformer": r"$\mathit{Transformer}$",  # termo estrangeiro: itálico
    "technique.dl_other": "Outra DL",
    "technique.hybrid": "Híbrida",
}
FEATURE_LABELS_PT = {
    "features.tracks": "Trilhas (PCB bruta)",
    "features.holes": "Furos/Vias (PCB bruta)",
    "features.bare_pcb_other": "Outro (PCB bruta)",
    "features.solder_insufficient": "Insuficiente (solda)",
    "features.solder_excess": "Excesso (solda)",
    "features.solder_bridge": "Ponte/curto (solda)",
    "features.solder_ball": "Bola (solda)",
    "features.solder_void": "Vazios (solda)",
    "features.solder_crack": "Trincas/solda fria (solda)",
    "features.solder_other": "Outro (solda)",
    "features.missing_component": "Componente ausente (PCBA)",
    "features.wrong_component": "Componente errado (PCBA)",
    "features.orientation": "Orientação/polaridade (PCBA)",
    "features.component_tombstone": "Tombstone (PCBA)",
    "features.component_billboard": "Billboard (PCBA)",
    "features.component_alignment_overhang": "Alinhamento (PCBA)",
    "features.component_other": "Outro (PCBA)",
    "features.cosmetic": "Cosmético",
    "features.other": "Outro",
}
FEATURE_GROUPS_PT = [
    ("Defeitos de PCB bruta", ["features.tracks", "features.holes", "features.bare_pcb_other"]),
    ("Defeitos de solda", ["features.solder_insufficient", "features.solder_excess", "features.solder_bridge",
                           "features.solder_ball", "features.solder_void", "features.solder_crack", "features.solder_other"]),
    ("Defeitos de montagem (PCBA)", ["features.missing_component", "features.wrong_component", "features.orientation",
                                     "features.component_tombstone", "features.component_billboard",
                                     "features.component_alignment_overhang", "features.component_other"]),
    ("Cosméticos", ["features.cosmetic"]),
    ("Outros", ["features.other"]),
]
FEATURE_GROUP_COLORS = [hsl(130, 27, 60, .95), hsl(0, 0, 68, .95), hsl(347, 70, 72, .95),
                        hsl(204, 88, 70, .95), hsl(284, 88, 70, .95)]
FEATURE_GROUP_EDGES = [hsl(144, 83, 28, .75), hsl(0, 0, 38, .75), hsl(347, 70, 39, .75),
                       hsl(219, 100, 40, .75), hsl(284, 82, 47, .75)]


# ==============================================================================
# HELPERS DE RENDERIZAÇÃO
# ==============================================================================
def fmt_ptbr(v):
    """1234 -> '1.234' (separador de milhares pt-BR)"""
    return f"{int(round(v)):,}".replace(",", ".")

def catmull_rom(xs, ys, n=10):
    """Suavização (equivalente visual ao tension:0.25 do Chart.js), com piso em 0
    (contagens nunca ficam negativas — o Chart.js não faz overshoot abaixo de zero)."""
    xs = np.asarray(xs, float)
    ys = np.asarray(ys, float)
    if len(xs) < 2:
        return xs, ys
    ox, oy = [xs[0:1]], [ys[0:1]]
    for i in range(len(xs) - 1):
        p0, p3 = max(i - 1, 0), min(i + 2, len(xs) - 1)
        t = np.linspace(0, 1, n + 1)
        x = 0.5 * ((2 * xs[i]) + (-xs[p0] + xs[i + 1]) * t
                  + (2 * xs[p0] - 5 * xs[i] + 4 * xs[i + 1] - xs[p3]) * t ** 2
                  + (-xs[p0] + 3 * xs[i] - 3 * xs[i + 1] + xs[p3]) * t ** 3)
        y = 0.5 * ((2 * ys[i]) + (-ys[p0] + ys[i + 1]) * t
                  + (2 * ys[p0] - 5 * ys[i] + 4 * ys[i + 1] - ys[p3]) * t ** 2
                  + (-ys[p0] + 3 * ys[i] - 3 * ys[i + 1] + ys[p3]) * t ** 3)
        ox.append(x[1:])
        oy.append(y[1:])
    out_x = np.concatenate(ox)
    out_y = np.clip(np.concatenate(oy), 0, None)
    return out_x, out_y

def _scale(w_in):
    """Escala tipográfica: figuras de meia-largura usam texto proporcionalmente menor."""
    return 0.85 if w_in < 6 else 1.0

def new_figure(w_in, h_in):
    """Figura limpa (sem título/subtítulo — a legenda é fornecida pelo LaTeX
    fora da imagem). constrained_layout cuida das margens de labels/ticks."""
    scale = _scale(w_in)
    fig, ax = plt.subplots(figsize=(w_in, h_in), dpi=DPI, constrained_layout=True)
    fig.patch.set_facecolor("white")
    # Grade completa: verticais (eixo X) E horizontais (eixo Y) — como no web
    ax.grid(True, color="#dddddd", linewidth=0.7, zorder=0)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.tick_params(axis="both", labelsize=FS_TICK * scale)
    return fig, ax, scale

def _save(fig, path):
    fig.savefig(path, dpi=DPI, facecolor="white")
    plt.close(fig)

def hbar_chart(path, labels, values, colors, edges=None,
               w=6.0, h=2.5, xlabel="Quantidade de artigos"):
    """Barras horizontais (mesma orientação do indexAxis:'y' do Chart.js).
    labels/values já ordenados (maior primeiro), como no JS.
    Barras ocupam 72% do espaço (barPercentage 0.9 × categoryPercentage 0.8,
    defaults do Chart.js) e a grade horizontal cai nas FRESTAS entre as barras
    (não no meio delas)."""
    if all(v == 0 for v in values):
        print(f"  [pulado - sem dados] {path.name}")
        return
    scale = _scale(w)
    labels = list(reversed(labels))
    values = list(reversed(values))
    colors = list(reversed(colors))
    edges = list(reversed(edges)) if edges else None
    fig, ax, _ = new_figure(w, h)
    y = np.arange(len(labels))
    ax.barh(y, values, color=colors, edgecolor=edges if edges else "none",
            height=0.72, linewidth=1.0, zorder=3)
    ax.set_yticks(y)
    ax.set_yticklabels(labels, fontsize=FS_TICK * scale)
    # grade horizontal nas frestas entre as barras (e não no meio delas)
    ax.grid(False, which="major", axis="y")
    ax.yaxis.set_minor_locator(FixedLocator(np.arange(-0.5, len(labels), 1)))
    ax.grid(True, which="minor", axis="y", color="#dddddd", linewidth=0.7)
    ax.set_xlabel(xlabel, fontsize=FS_AXIS * scale)
    ax.set_xlim(0, (max(values) or 1) * 1.18)
    ax.xaxis.set_major_formatter(FuncFormatter(lambda v, p: fmt_ptbr(v)))
    vmax = max(values) or 1
    for yi, v in zip(y, values):
        if v > 0:
            if v < vmax / 2:
                ax.text(v + vmax * 0.01, yi, fmt_ptbr(v), va="center", ha="left",
                        fontsize=FS_VALUE * scale, color="#333")
            else:
                ax.text(v - vmax * 0.01, yi, fmt_ptbr(v), va="center", ha="right",
                        fontsize=FS_VALUE * scale, color="white", fontweight="bold")
    _save(fig, path)

def vbar_chart(path, labels, values, colors, edges=None,
               w=7.5, h=2.8, ylabel="Frequência"):
    """Barras verticais (histogramas / SMT-THT / escopo)."""
    if all(v == 0 for v in values):
        print(f"  [pulado - sem dados] {path.name}")
        return
    scale = _scale(w)
    fig, ax, _ = new_figure(w, h)
    x = np.arange(len(labels))
    ax.bar(x, values, color=colors, edgecolor=edges if edges else "none",
           width=0.72, linewidth=1.0, zorder=3)
    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=FS_TICK * scale)
    # grade vertical nas frestas entre as barras (e não no meio delas)
    ax.grid(False, which="major", axis="x")
    ax.xaxis.set_minor_locator(FixedLocator(np.arange(-0.5, len(labels), 1)))
    ax.grid(True, which="minor", axis="x", color="#dddddd", linewidth=0.7)
    ax.set_ylabel(ylabel, fontsize=FS_AXIS * scale)
    ax.set_xlim(-0.6, len(labels) - 0.4)
    ax.set_ylim(0, (max(values) or 1) * 1.15)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, p: fmt_ptbr(v)))
    vmax = max(values) or 1
    for xi, v in zip(x, values):
        if v > 0:
            ax.text(xi, v + vmax * 0.015, fmt_ptbr(v), ha="center", va="bottom",
                    fontsize=FS_VALUE * scale, color="#333", fontweight="bold")
    _save(fig, path)

def line_chart(path, years, datasets, w=7.5, h=2.7,
               ylabel="Quantidade de artigos", stacked=False, xtick_step=None):
    """datasets: [(label_pt, values, line_color, fill_color)].
    `years` deve ser o intervalo CONTÍGUO (anais sem artigos entram como zero,
    preenchidos pelo chamador) e o eixo vai exatamente do 1.º ao último ano.

    stacked=False (padrão): linhas + bolas sem shading (fill desligado no web).
    stacked=True: replica EXATAMENTE o modo "Cumulative + Stacked" do web
    (stats_domain.js + stats_core.js + stats_charts.js, Chart.js 4.5.0):
      - cumulativo: soma prefixa por dataset (stats_core.js::calculateCumulativeData)
      - empilhado: escala Y acumulada. O web usa `fill: true` ⇒ alvo 'origin'
        (cada dataset sombreado até a linha de zero), o que faz as linhas
        MENORES sumir debaixo do shading da maior; aqui o shading (mesmas
        cores, opaco) preenche a banda ENTRE as curvas empilhadas vizinhas,
        e TODAS as linhas/bolas são desenhadas por cima (todas visíveis)
      - reorderDatasetsForStacking: datasets ordenados pelo somatório CRESCENTE
        dos dados (cumulativos) — menor no fundo, maior no topo
      - tensão 0.25 → Catmull-Rom aplicado às curvas JÁ EMPILHADAS (o Chart.js
        empilha os valores crus e só depois suaviza a linha)
      - legenda: "label  (valor final)" (stats_charts.js::cumulativeLegendLabels,
        que lê ds.data — o acumulado PRÓPRIO do dataset, não o empilhado)
    """
    if not years or all(all(v == 0 for v in d[1]) for d in datasets):
        print(f"  [pulado - sem dados] {path.name}")
        return
    scale = _scale(w)
    fig, ax, _ = new_figure(w, h)

    if stacked:
        # 1) cumulativo por dataset (calculateCumulativeData)
        items = []
        for label, vals, lc, fc in datasets:
            cum = list(np.cumsum([float(v) for v in vals]))
            items.append([label, cum, lc, fc])
        # 2) reorderDatasetsForStacking: soma dos dados (cumulativos) crescente
        items.sort(key=lambda it: sum(it[1]))
        # 3) empilhado (o Chart.js empilha os valores crus; a suavização vem depois)
        base = [0.0] * len(years)
        curves = []
        for label, cum, lc, fc in items:
            base = [b + c for b, c in zip(base, cum)]
            curves.append([label, cum, lc, fc, base[:]])
        # 4) suavização (tension 0.25 ≙ Catmull-Rom) sobre as curvas empilhadas
        for c in curves:
            c.append(catmull_rom(years, c[4]))
        # 5) desenhos: primeiro as BANDAS sombreadas (entre as curvas
        #    empilhadas vizinhas, opaco — o "shading" do modo empilhado), depois
        #    TODAS as linhas + bolas por cima, para todas as linhas ficarem
        #    visíveis (no web, fill:'origin' cobria as linhas menores)
        lower = None
        for label, _own, lc, fc, raw, (xs2, ys2) in curves:
            # banda entre a curva anterior (ou o zero) e esta — ambas na grade
            # interpolada de xs2 (mesmo número de pontos)
            if lower is None:
                lower = np.zeros_like(np.asarray(xs2))
            ax.fill_between(xs2, lower, ys2, color=opaque(fc), zorder=1)
            lower = np.asarray(ys2)
        for i, (label, _own, lc, fc, raw, (xs2, ys2)) in enumerate(curves):
            ax.plot(xs2, ys2, color=lc, linewidth=LINE_W, zorder=2)
            ax.scatter(list(years), raw, s=POINT_AREA, color=lc,
                       edgecolor="white", linewidth=0.5, zorder=3)
        # 6) legenda: valor final do acumulado PRÓPRIO de cada dataset
        #    (cumulativeLegendLabels lê ds.data, que no web NÃO está empilhado)
        labs = [f"{lab}  ({fmt_ptbr(int(round(own[-1])))})"
                for lab, own, _, _, _, _ in curves]
        legend_items = curves
        ymax_series = [c[4] for c in curves]
    else:
        for label, vals, lc, fc in datasets:
            xs, ys = list(years), list(vals)
            if len(xs) > 2:
                xs2, ys2 = catmull_rom(xs, ys)
                ax.plot(xs2, ys2, color=lc, linewidth=LINE_W, zorder=3)
            else:
                ax.plot(xs, ys, color=lc, linewidth=LINE_W, zorder=3)
            ax.scatter(xs, ys, s=POINT_AREA, color=lc, edgecolor="white",
                       linewidth=0.5, zorder=4)
        labs = [lab for lab, _, _, _ in datasets]
        legend_items = datasets
        ymax_series = [d[1] for d in datasets]

    # Ticks do eixo X: p/ intervalos longos rotula a cada N anos
    # (xtick_step=None → automático: 1 p/ ≤30 anos, senão ceil(n/25))
    step = xtick_step or (1 if len(years) <= 30 else int(math.ceil(len(years) / 25)))
    xticks = years[::step]
    ax.set_xticks(xticks)
    ax.set_xticklabels([str(y) for y in xticks], fontsize=FS_TICK * scale,
                       rotation=45, ha="right")
    ax.set_ylabel(ylabel, fontsize=FS_AXIS * scale)
    # Eixo exato: começa no 1.º ano e termina no último (sem folga nas bordas)
    ax.set_xlim(min(years), max(years))
    # folga no topo para a legenda (dentro do eixo, como no Chart.js) não cobrir os dados
    ymax = max(max(v) for v in ymax_series) or 1
    ax.set_ylim(0, ymax * 1.28)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    # Legenda com BOLSAS (sem traço de linha)
    handles = [Line2D([0], [0], color=it[2], linestyle="None", marker="o",
                      markersize=8, markeredgecolor="white", markeredgewidth=0.6)
               for it in legend_items]
    # empilhado: legendas com "(N)" são longas → 2 colunas (4 linhas)
    ncol = 2 if stacked else (4 if len(labs) >= 6 else (3 if len(labs) >= 3 else 2))
    ax.legend(handles, labs, loc="upper center", ncol=ncol, fontsize=FS_LEGEND * scale,
              frameon=True, framealpha=0.92, edgecolor="#cccccc", fancybox=True,
              columnspacing=1.2, handletextpad=0.6)
    _save(fig, path)

def contiguous_years(d):
    """Intervalo completo de anos do dicionário (anos sem artigos → zero)."""
    if not d:
        return []
    return list(range(min(d), max(d) + 1))

# ==============================================================================
# PRINCIPAL
# ==============================================================================
def main():
    print(f"Banco: {DB_FILE}")
    conn = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True)
    total_db = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    print(f"Total no banco: {total_db}")

    server_papers = fetch_papers(conn)
    print(f"Apos filtros server-side (offtopic oculto, {YEAR_FROM}–{YEAR_TO}, ≥{MIN_PAGE_COUNT} p.): {len(server_papers)}")

    state = {
        "search": SEARCH.lower(),
        "hide_approved": HIDE_APPROVED,
        "tri_state": TRI_STATE,
        "inclusion": INCLUSION_ACTIVE,
        "hide_offtopic": HIDE_OFFTOPIC,
        "min_page_count": MIN_PAGE_COUNT,
        "year_from": YEAR_FROM,
        "year_to": YEAR_TO,
    }
    visible = [p for p in server_papers if paper_matches_filters(p, state)]
    print(f"Apos filtros client-side (xray=only_false, pcba=1): {len(visible)}")

    od = [p for p in visible if p.get("id") == OPEN_DETAILS]
    print(f"Paper da open_details '{OPEN_DETAILS}': "
          f"{'visível ✔' if od else 'NÃO está no conjunto filtrado ✘ (não afeta as estatísticas)'}")

    st = compute_stats(visible)
    c = st["counts"]
    n = len(visible)

    OUT_DIR.mkdir(parents=True, exist_ok=True)

    # ---- Tipos de publicação (totais, p/ cores das linhas) ----
    pub_totals = {}
    for year_data in st["pub_types"].values():
        for t, v in year_data.items():
            pub_totals[t] = pub_totals.get(t, 0) + v
    all_pub_types = sorted(pub_totals.keys())  # ordem alfabética = mesma do JS

    # ---- 3. Distribuição de técnicas — ÚLTIMOS 3 ANOS do conjunto ----
    t3 = {}
    if st["techniques"]:
        max_year = max(st["techniques"])
        win3 = list(range(max_year - 2, max_year + 1))
        for y in win3:
            for f, v in st["techniques"].get(y, {}).items():
                t3[f] = t3.get(f, 0) + v
        print(f"Gráfico 03: janela = {win3[0]}–{win3[-1]} (últimos 3 anos com dados)")
    tech_items = sorted([(f, t3.get(f, 0)) for f in TECHNIQUE_FIELDS],
                        key=lambda kv: (-kv[1], kv[0]))
    tlabels = [TECH_LABELS_PT[f] for f, _ in tech_items]
    tvalues = [v for _, v in tech_items]
    tcolors = [TECH_COLORS[TECHNIQUE_FIELDS.index(f)] for f, _ in tech_items]
    tedges = [TECH_EDGE[TECHNIQUE_FIELDS.index(f)] for f, _ in tech_items]
    hbar_chart(OUT_DIR / "03_distribuicao_de_tecnicas_3a.png",
               tlabels, tvalues, tcolors, edges=tedges, w=6.0, h=2.4)

    # ---- 4. Distribuição de características — somente DEFECTS DE PCBA ----
    # (família PCBA: todas as barras na cor do grupo, como no web com Group on)
    pcba_items = sorted([(f, c.get(f, 0)) for f in INCLUSION_FIELDS["pcba"]],
                        key=lambda kv: (-kv[1], kv[0]))
    flabels = [FEATURE_LABELS_PT[f] for f, _ in pcba_items]
    fvalues = [v for _, v in pcba_items]
    pcba_color = FEATURE_GROUP_COLORS[2]   # índice 2 = "Defeitos de montagem (PCBA)"
    pcba_edge = FEATURE_GROUP_EDGES[2]
    hbar_chart(OUT_DIR / "04_distribuicao_de_caracteristicas_pcba.png",
               flabels, fvalues, [pcba_color] * len(flabels),
               edges=[pcba_edge] * len(flabels), w=6.0, h=2.2)

    # ---- 5. Tipos de publicação por ano (eixo contínuo, anos vazios = 0) ----
    years5 = contiguous_years(st["pub_types"])
    ds5 = []
    for i, t in enumerate(all_pub_types):
        vals = [st["pub_types"].get(y, {}).get(t, 0) for y in years5]
        ds5.append((PUB_TYPE_PT.get(t, t), vals, pubtype_line(i), pubtype_color(i)))
    line_chart(OUT_DIR / "05_tipos_de_publicacao_por_ano.png", years5, ds5)

    # ---- 6. Survey vs. primários por ano ----
    years6 = contiguous_years(st["survey_impl"])
    sv = [st["survey_impl"].get(y, {}).get("surveys", 0) for y in years6]
    im = [st["survey_impl"].get(y, {}).get("impl", 0) for y in years6]
    line_chart(OUT_DIR / "06_survey_vs_primarios_por_ano.png", years6,
               [("Revisões (survey)", sv, SURVEY_LINE, SURVEY_FILL),
                ("Artigos primários", im, PRIMARY_LINE, PRIMARY_FILL)])

    # ---- 7. Técnicas por ano ----
    years7 = contiguous_years(st["techniques"])
    ds7 = []
    for i, f in enumerate(TECHNIQUE_FIELDS):
        vals = [st["techniques"].get(y, {}).get(f, 0) for y in years7]
        ds7.append((TECH_LABELS_PT[f], vals, TECH_EDGE[i], TECH_COLORS[i]))
    line_chart(OUT_DIR / "07_tecnicas_por_ano.png", years7, ds7)

    # ---- 8. Características por ano (agregado por família, como no JS) ----
    years8 = contiguous_years(st["features"])
    ds8 = []
    for (gname, gfields), gc, ge in zip(FEATURE_GROUPS_PT, FEATURE_GROUP_COLORS, FEATURE_GROUP_EDGES):
        vals = [sum(st["features"].get(y, {}).get(f, 0) for f in gfields) for y in years8]
        ds8.append((gname, vals, ge, gc))
    line_chart(OUT_DIR / "08_caracteristicas_por_ano.png", years8, ds8)

    # ---- 13. Técnicas por ano — CUMULATIVA + EMPILHADA, DESDE 1980 ----
    # (mesmo pipeline da query, mas year_from=1980 — é o gráfico "desde 1980";
    #  replica o modo Cumulative+Stacked da Statistics modal, c/ shading opaco)
    YEAR_FROM_FULL = 1980
    server_full = fetch_papers(conn, YEAR_FROM_FULL, YEAR_TO)
    state_full = {**state, "year_from": YEAR_FROM_FULL}
    visible_full = [p for p in server_full if paper_matches_filters(p, state_full)]
    st_full = compute_stats(visible_full)
    print(f"\nConjunto 'desde 1980' ({YEAR_FROM_FULL}–{YEAR_TO}, mesmos filtros): {len(visible_full)}")
    years_full = contiguous_years(st_full["techniques"])
    if years_full:
        # eixo começa em 1980 mesmo se o 1.º artigo for de ano posterior
        years_full = list(range(min(YEAR_FROM_FULL, years_full[0]), years_full[-1] + 1))
    ds13 = []
    for i, f in enumerate(TECHNIQUE_FIELDS):
        vals = [st_full["techniques"].get(y, {}).get(f, 0) for y in years_full]
        ds13.append((TECH_LABELS_PT[f], vals, TECH_EDGE[i], TECH_COLORS[i]))
    line_chart(OUT_DIR / "13_tecnicas_por_ano_cumulativas_empilhadas.png",
               years_full, ds13, h=2.7, stacked=True)

    # ==================================================================
    # FIGURAS DA DISSERTAÇÃO (cap. 3, seção 3.2) — populações do rascunho
    # ==================================================================
    def year_of(p):
        try:
            return int(p.get("year"))
        except (TypeError, ValueError):
            return None

    def is_survey_p(p):
        return field_is_true(p["classification"] or {}, p["main_certainty"] or {}, "is_survey")

    def funnel_state(yf, yt, mpc, xray="all", pcba=False):
        return {
            "search": "", "hide_approved": False,
            "tri_state": {"survey": "all", "tht": "all", "smt": "all",
                          "xray": xray, "dataset": "all"},
            "inclusion": {"pcb": False, "solder": False, "pcba": pcba,
                          "cosmetic": False, "other_features": False},
            "hide_offtopic": True, "min_page_count": mpc,
            "year_from": yf, "year_to": yt,
        }

    def br(n):
        return f"{n:,}".replace(",", " ")  # separador de milhares pt-BR

    # Um único fetch on-topic (sem outros filtros) deriva todas as etapas
    ontopic_all = fetch_papers(conn, None, None, min_page_count=None)
    f1 = [p for p in ontopic_all if paper_matches_filters(p, funnel_state(None, None, None))]
    f2 = [p for p in f1 if paper_matches_filters(p, funnel_state(2007, 2026, None))]
    f3 = [p for p in f2 if paper_matches_filters(p, funnel_state(2007, 2026, MIN_PAGE_COUNT))]
    f4 = [p for p in f3 if paper_matches_filters(p, funnel_state(2007, 2026, MIN_PAGE_COUNT, xray="only_false"))]
    f5 = [p for p in f4 if paper_matches_filters(p, funnel_state(2007, 2026, MIN_PAGE_COUNT, xray="only_false", pcba=True))]
    no_year = sum(1 for p in ontopic_all if year_of(p) is None)
    lt2007 = sum(1 for p in ontopic_all if year_of(p) is not None and year_of(p) < 2007)
    print("\n=== Conferência c/ o rascunho — FUNIL (seção 3.2.1) ===")
    print(f"  1. off-topic removidos: {br(total_db - len(ontopic_all))} | on-topic: {br(len(ontopic_all))} (sem ano: {no_year})")
    print(f"     [rascunho: 66.021 / 2.853]")
    print(f"  2. anteriores a 2007: {br(lt2007)} | 2007–2026: {br(len(f2))}")
    print(f"     [rascunho: 588 / 2.107]")
    print(f"  3. removidos <4 páginas: {br(len(f2) - len(f3))} | restam: {br(len(f3))}")
    print(f"     [rascunho: 37 / 2.070]")
    print(f"  4. removidos raios-X: {br(len(f3) - len(f4))} | restam: {br(len(f4))}")
    print(f"     [rascunho: 63 / 2.007]")
    print(f"  5. removidos não-PCBA: {br(len(f4) - len(f5))} | conjunto final: {len(f5)}")
    print(f"     [rascunho: 1.754 / 253]")
    same = len(f5) == len(visible) and {p["id"] for p in f5} == {p["id"] for p in visible}
    print(f"     conjunto final == query da URL: {'✔' if same else '✘ DIVERGE'}")

    # ---- Conferência: tabela 3.2.2 (conjunto 253) ----
    surveys = [p for p in visible if is_survey_p(p)]
    primary_papers = [p for p in visible if not is_survey_p(p)]
    def venue_counts(pars):
        j = sum(1 for p in pars if map_pub_type(p.get("type")) == "Journal")
        cf = sum(1 for p in pars if map_pub_type(p.get("type")) == "Conference")
        return j, cf
    j_all, c_all = venue_counts(visible)
    j_p, c_p = venue_counts(primary_papers)
    j_s, c_s = venue_counts(surveys)
    print("\n=== Conferência c/ o rascunho — Tabela 3.2.2 (conjunto 253) ===")
    print(f"  primários: {len(primary_papers)} | revisões: {len(surveys)} | total: {len(visible)}  [rascunho: 229/24/253]")
    print(f"  revistas: primários {j_p} | revisões {j_s} | total {j_all}  [rascunho: 78/15/91]")
    print(f"  conferências: primários {c_p} | revisões {c_s} | total {c_all}  [rascunho: 79/5/83]")
    print(f"  outros veículos (tese, relatório, ...): {len(visible) - j_all - c_all}")

    # ---- Conferência: seção 3.2.6 (2024–2026, primários) ----
    recent_p = [p for p in primary_papers if year_of(p) is not None and 2024 <= year_of(p) <= 2026]
    rec_smt = sum(1 for p in recent_p if field_is_true(p["classification"] or {}, p["main_certainty"] or {}, "is_smt"))
    rec_tht = sum(1 for p in recent_p if field_is_true(p["classification"] or {}, p["main_certainty"] or {}, "is_through_hole"))
    print("\n=== Conferência c/ o rascunho — seção 3.2.6 (2024–2026, só primários) ===")
    print(f"  trabalhos recentes: {len(recent_p)}  [rascunho: 89]  |  SMT:THT = {rec_smt}:{rec_tht}  [rascunho: 55:7]")

    def model_names(p):
        c = p["classification"] or {}
        v = get_path(c, "technique.model") or get_path(c, "model") or get_path(c, "model_name")
        if not v:
            return []
        return [m.strip() for m in re.split(r"[,;]", str(v)) if m.strip()]
    mc = Counter(m for p in recent_p for m in model_names(p))
    print("  nomes de modelo (top 30 — p/ a tabela 'Nomes de modelo mais frequentes'):")
    for name, n2 in mc.most_common(30):
        print(f"    {n2:3d}  {name}")

    # ==================================================================
    # cap32_journal_conference_stacked_1974 (seção 3.1)
    # TODAS as publicações on-topic, 1974–2026 (sem filtros de página/rx/PCBA)
    # ==================================================================
    jc1974 = {}
    other1974 = 0
    for p in ontopic_all:
        yr = year_of(p)
        if yr is None or yr < 1974 or yr > YEAR_TO:
            continue
        t = map_pub_type(p.get("type"))
        if t in ("Journal", "Conference"):
            jc1974.setdefault(yr, {"Journal": 0, "Conference": 0})[t] += 1
        else:
            other1974 += 1
    tot_j = sum(v["Journal"] for v in jc1974.values())
    tot_c = sum(v["Conference"] for v in jc1974.values())
    print("\n=== Conferência c/ o rascunho — seção 3.1 (1974–2026, todas on-topic) ===")
    print(f"  revistas {tot_j} | conferências {tot_c} | outros/sem tipo {other1974}  [fig. antiga: 1205/868 até 2025]")
    print(f"  on-topic antes de 1974 (fora do eixo): {sum(1 for p in ontopic_all if year_of(p) is not None and year_of(p) < 1974)}")
    years1974 = list(range(1974, (max(jc1974) if jc1974 else YEAR_TO) + 1))
    ds1974 = [
        ("Periódico", [jc1974.get(y, {}).get("Journal", 0) for y in years1974], JOURNAL_LINE, JOURNAL_FILL),
        ("Conferência", [jc1974.get(y, {}).get("Conference", 0) for y in years1974], CONF_LINE, CONF_FILL),
    ]
    line_chart(OUT_DIR / "cap32_journal_conference_stacked_1974.png", years1974, ds1974,
               h=2.7, stacked=True, xtick_step=2)

    # ---- cap32_distr_survey_impl_20a (conjunto 253, 2007–2026) ----
    line_chart(OUT_DIR / "cap32_distr_survey_impl_20a.png", years6,
               [("Revisões (survey)", sv, SURVEY_LINE, SURVEY_FILL),
                ("Artigos primários", im, PRIMARY_LINE, PRIMARY_FILL)])

    # ---- cap32_distr_journal_conference_20a (conjunto 253; só revista × conferência) ----
    dsjc = [
        ("Periódico", [st["pub_types"].get(y, {}).get("Journal", 0) for y in years5], JOURNAL_LINE, JOURNAL_FILL),
        ("Conferência", [st["pub_types"].get(y, {}).get("Conference", 0) for y in years5], CONF_LINE, CONF_FILL),
    ]
    line_chart(OUT_DIR / "cap32_distr_journal_conference_20a.png", years5, dsjc)

    # ---- cap32_distr_technique_20a (somente primários — revisões removidas, como no rascunho) ----
    st_prim = compute_stats(primary_papers)
    years7p = contiguous_years(st_prim["techniques"])
    ds7p = []
    for i, f in enumerate(TECHNIQUE_FIELDS):
        vals = [st_prim["techniques"].get(y, {}).get(f, 0) for y in years7p]
        ds7p.append((TECH_LABELS_PT[f], vals, TECH_EDGE[i], TECH_COLORS[i]))
    line_chart(OUT_DIR / "cap32_distr_technique_20a.png", years7p, ds7p)

    # ---- cap32_distr_technique_total_5a (2024–2026, só primários) ----
    st_rec = compute_stats(recent_p)
    rec_tech = {f: sum(st_rec["techniques"].get(y, {}).get(f, 0) for y in range(2024, YEAR_TO + 1))
                for f in TECHNIQUE_FIELDS}
    tech_items5 = sorted([(f, rec_tech[f]) for f in TECHNIQUE_FIELDS], key=lambda kv: (-kv[1], kv[0]))
    hbar_chart(OUT_DIR / "cap32_distr_technique_total_5a.png",
               [TECH_LABELS_PT[f] for f, _ in tech_items5],
               [v for _, v in tech_items5],
               [TECH_COLORS[TECHNIQUE_FIELDS.index(f)] for f, _ in tech_items5],
               edges=[TECH_EDGE[TECHNIQUE_FIELDS.index(f)] for f, _ in tech_items5],
               w=6.0, h=2.4)

    # ---- cap32_distr_feature_total_5a (2024–2026, só primários; SOMENTE PCBA) ----
    # (PCBA é o único grupo em escopo nesta dissertação: as 7 classes individuais,
    #  como no gráfico 04, mas sobre o conjunto recente)
    pcba5 = []
    for f in INCLUSION_FIELDS["pcba"]:
        v = sum(st_rec["features"].get(y, {}).get(f, 0) for y in range(2024, YEAR_TO + 1))
        pcba5.append((f, v))
    pcba5.sort(key=lambda kv: (-kv[1], kv[0]))
    print("  defeitos de PCBA (2024–2026, primários):")
    for f, v in pcba5:
        print(f"    {FEATURE_LABELS_PT[f]}: {v}")
    pcba_color5 = FEATURE_GROUP_COLORS[2]
    pcba_edge5 = FEATURE_GROUP_EDGES[2]
    hbar_chart(OUT_DIR / "cap32_distr_feature_total_5a.png",
               [FEATURE_LABELS_PT[f] for f, _ in pcba5],
               [v for _, v in pcba5],
               [pcba_color5] * len(pcba5), edges=[pcba_edge5] * len(pcba5),
               w=6.0, h=2.2)

    # Gráficos do esquema antigo (01, 02, 09, 10, 11, 12) não existem neste script.

    print(f"\nGráficos em: {OUT_DIR}")
    for f in sorted(OUT_DIR.glob("*.png")):
        print(f"  {f.name}")

    # Resumo para conferência
    print("\n--- Resumo das contagens (mesmas da Statistics modal) ---")
    print(f"  Survey: {c.get('is_survey')}  | THT: {c.get('is_through_hole')}  | SMT: {c.get('is_smt')}  | "
          f"X-Ray: {c.get('is_x_ray')}  | Dataset: {c.get('technique.available_dataset')}")
    print(f"  Técnicas: " + ", ".join(f"{TECH_LABELS_PT[f]}={c.get(f, 0)}" for f in TECHNIQUE_FIELDS))
    print(f"  Características: " + ", ".join(f"{FEATURE_LABELS_PT[f]}={c.get(f, 0)}" for f in FEATURE_FIELDS))

    # Totais acumulados do gráfico 13 (mesmos números que a legenda do web mostra: "label  (N)")
    print(f"\n--- Acumulado {YEAR_FROM_FULL}–{YEAR_TO} (gráfico 13; confira c/ a legenda do web) ---")
    for i, f in enumerate(TECHNIQUE_FIELDS):
        tot = sum(st_full["techniques"].get(y, {}).get(f, 0) for y in years_full)
        print(f"  {TECH_LABELS_PT[f]}: {tot}")

if __name__ == "__main__":
    main()
