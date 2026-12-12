#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
生成「华南 ECMWF IFS 预报图」系列：

  - combined: 500hPa 高度 + 850hPa 风 + 6 小时降雨
  - t2m:      2m 气温
  - h500:     500hPa 高度 + 500hPa 风
  - rain24:   24 小时降雨
  - mslp:     海平面气压
  - wind10:   10m 风场
  - wind925:  925hPa 风场
  - gust24:   24 小时极大阵风
  - cape:     CAPE
  - kindex:   K 指数
  - pwat:     可降水量（PWAT）
  - rh2m:     2m 相对湿度
  - rh500:    500hPa 相对湿度
  - cloud:    总云量

数据来自 Open-Meteo 的 ECMWF IFS 0.25° 单次运行接口（底层为 ECMWF IFS）。
输出为静态 PNG 和每个产品自己的 manifest.json，供 server.py 直接读取，
网站运行时不需要安装 matplotlib / cartopy。

用法：
  python ecmwf_chart.py                         # 自动选择最新可用起报场并抓取
  python ecmwf_chart.py --run 2026-10-20T00:00  # 指定起报场
  python ecmwf_chart.py --input cache/grid.json --run 2026-10-20T00:00
  python ecmwf_chart.py --products t2m,h500    # 只更新部分产品

依赖（仅生成时需要）：
  numpy matplotlib cartopy scipy
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "ecmwf"
TZ_CN = timezone(timedelta(hours=8))
UTC = timezone.utc
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36"

DOMAINS = {
    # 默认华南范围：16–28°N，105–121°E（0.5° 输入、0.25° 绘图，精度翻倍）
    "sc": {
        "west": 105.0, "south": 16.0, "east": 121.0, "north": 28.0,
        "fetch_step": 0.5, "fine_step": 0.25,
    },
    # 东亚范围：0–50°N，80–140°E
    "ea": {
        "west": 80.0, "south": 0.0, "east": 140.0, "north": 50.0,
        "fetch_step": 2.5, "fine_step": 0.5,
    },
}
DEFAULT_DOMAIN = "sc"
WEST, SOUTH, EAST, NORTH = 105.0, 16.0, 121.0, 28.0
FINE_STEP = 0.25
# 240h 数据量较大，下载网格按 domain 的 fetch_step；绘图用 fine_step。
LEADS = list(range(24, 241, 6))
OVERVIEW_STEPS = list(range(24, 241, 12))  # 总览：每 12 小时一个，共 19 个小图
SINGLE_RUN_URL = "https://single-runs-api.open-meteo.com/v1/forecast"
MAIN_RUN_URL = "https://api.open-meteo.com/v1/forecast"

# Open-Meteo 的调用量按「地点数 × 变量组数（每 10 个变量算 1 份）」计。
# 变量组越多、地点越多，消耗越大；这里压到 3 组（每组 ≤10 个变量），
# 一次更新约 825×3 + 525×1 ≈ 3000 次调用，2 次/天 ≈ 6000 次，低于免费额度 10000/天。
VAR_GROUPS = [
    [
        "temperature_2m",
        "precipitation",
        "geopotential_height_500hPa",
        "pressure_msl",
        "wind_speed_500hPa",
        "wind_direction_500hPa",
        "wind_speed_850hPa",
        "wind_direction_850hPa",
        "wind_speed_10m",
        "wind_direction_10m",
    ],
    [
        "wind_speed_925hPa",
        "wind_direction_925hPa",
        "wind_gusts_10m",
        "cape",
        "total_column_integrated_water_vapour",
        "cloud_cover",
        "temperature_850hPa",
        "dew_point_850hPa",
        "temperature_700hPa",
        "dew_point_700hPa",
    ],
    [
        "temperature_500hPa",
        "relative_humidity_2m",
        "relative_humidity_500hPa",
        "relative_humidity_850hPa",
        "temperature_925hPa",
        "relative_humidity_925hPa",
        "wind_speed_200hPa",
        "wind_direction_200hPa",
    ],
]

# 东亚区域只需要综合图和 500hPa 风场所需的变量（6 个，单组即可）。
EA_VAR_GROUPS = [
    [
        "precipitation",
        "geopotential_height_500hPa",
        "wind_speed_500hPa",
        "wind_direction_500hPa",
        "wind_speed_850hPa",
        "wind_direction_850hPa",
        "wind_speed_200hPa",
        "wind_direction_200hPa",
    ],
]

PRODUCTS = {
    "combined": {
        "subdir": "combined",
        "prefix": "ecmwf_southchina_",
        "title": "500hPa Height & 850hPa Wind & 6h Rainfall",
        "kind": "combined",
        "domain": "sc",
    },
    "combined_ea": {
        "subdir": "combined-ea",
        "prefix": "ecmwf_southchina_ea_",
        "title": "East Asia · 500hPa Height & 850hPa Wind & 6h Rainfall",
        "kind": "combined",
        "domain": "ea",
    },
    "t2m": {
        "subdir": "t2m",
        "prefix": "ecmwf_t2m_",
        "title": "2m Temperature",
        "kind": "t2m",
    },
    "theta_se850": {
        "subdir": "theta-se850",
        "prefix": "ecmwf_theta_se850_",
        "title": "θse & Wind at 850hPa",
        "kind": "theta_se850",
    },
    "vapor925": {
        "subdir": "vapor925",
        "prefix": "ecmwf_vapor925_",
        "title": "Vapor Flux at 925hPa",
        "kind": "vapor925",
    },
    "showalter": {
        "subdir": "showalter",
        "prefix": "ecmwf_showalter_",
        "title": "Showalter Index (°C)",
        "kind": "showalter",
    },
    "wind200": {
        "subdir": "wind200",
        "prefix": "ecmwf_wind200_",
        "title": "Wind Stream & Divergence at 200hPa",
        "kind": "wind200",
    },
    "wind200_ea": {
        "subdir": "wind200-ea",
        "prefix": "ecmwf_wind200_ea_",
        "title": "East Asia · Wind Stream & Divergence at 200hPa",
        "kind": "wind200",
        "domain": "ea",
    },
    "mflux_div700": {
        "subdir": "mflux-div700",
        "prefix": "ecmwf_mflux_div700_",
        "title": "Moisture Flux Divergence & Wind at 700hPa",
        "kind": "mflux_div700",
    },
    "mflux_div925": {
        "subdir": "mflux-div925",
        "prefix": "ecmwf_mflux_div925_",
        "title": "Moisture Flux Divergence & Wind at 925hPa",
        "kind": "mflux_div925",
    },
    "sh925": {
        "subdir": "sh925",
        "prefix": "ecmwf_sh925_",
        "title": "Specific Humidity & Wind at 925hPa",
        "kind": "sh925",
    },
    "sweat": {
        "subdir": "sweat",
        "prefix": "ecmwf_sweat_",
        "title": "SWEAT Index",
        "kind": "sweat",
    },
    "shear": {
        "subdir": "shear",
        "prefix": "ecmwf_shear_",
        "title": "Wind Shear (500hPa-925hPa)",
        "kind": "shear",
    },
    "tdiff": {
        "subdir": "tdiff",
        "prefix": "ecmwf_tdiff_",
        "title": "Temperature Difference (850hPa-500hPa)",
        "kind": "tdiff",
    },
    "vort500": {
        "subdir": "vort500",
        "prefix": "ecmwf_vort500_",
        "title": "Vorticity & Wind at 500hPa",
        "kind": "vort500",
    },
    "theta_diff": {
        "subdir": "theta-diff",
        "prefix": "ecmwf_theta_diff_",
        "title": "θse Difference (500-850hPa)",
        "kind": "theta_diff",
    },
    "theta_se925": {
        "subdir": "theta-se925",
        "prefix": "ecmwf_theta_se925_",
        "title": "\u03b8se & Wind at 925hPa",
        "kind": "theta_se925",
    },
    "rh700": {
        "subdir": "rh700",
        "prefix": "ecmwf_rh700_",
        "title": "700hPa Relative Humidity",
        "kind": "rh700",
    },
    "rh850": {
        "subdir": "rh850",
        "prefix": "ecmwf_rh850_",
        "title": "850hPa Relative Humidity",
        "kind": "rh850",
    },
    "omega500": {
        "subdir": "omega500",
        "prefix": "ecmwf_omega500_",
        "title": "Vertical Velocity & Wind at 500hPa",
        "kind": "omega500",
    },
    "h500": {
        "subdir": "h500",
        "prefix": "ecmwf_h500_",
        "title": "Wind & Height at 500hPa",
        "kind": "h500",
        "domain": "sc",
    },
    "h500_ea": {
        "subdir": "h500-ea",
        "prefix": "ecmwf_h500_ea_",
        "title": "East Asia · Wind & Height at 500hPa",
        "kind": "h500",
        "domain": "ea",
    },
    "rain24": {
        "subdir": "rain24",
        "prefix": "ecmwf_rain24_",
        "title": "24h Precipitation (mm)",
        "kind": "rain24",
    },
    "mslp": {
        "subdir": "mslp",
        "prefix": "ecmwf_mslp_",
        "title": "Sea-level Pressure",
        "kind": "mslp",
    },
    "wind10": {
        "subdir": "wind10",
        "prefix": "ecmwf_wind10_",
        "title": "10m Wind",
        "kind": "wind10",
    },
    "wind925": {
        "subdir": "wind925",
        "prefix": "ecmwf_wind925_",
        "title": "925hPa Wind",
        "kind": "wind925",
    },
    "wind700": {
        "subdir": "wind700",
        "prefix": "ecmwf_wind700_",
        "title": "700hPa Wind",
        "kind": "wind700",
    },
    "gust24": {
        "subdir": "gust24",
        "prefix": "ecmwf_gust24_",
        "title": "24h Max Wind Gust",
        "kind": "gust24",
    },
    "cape": {
        "subdir": "cape",
        "prefix": "ecmwf_cape_",
        "title": "CAPE",
        "kind": "cape",
    },
    "kindex": {
        "subdir": "kindex",
        "prefix": "ecmwf_kindex_",
        "title": "K Index",
        "kind": "kindex",
    },
    "pwat": {
        "subdir": "pwat",
        "prefix": "ecmwf_pwat_",
        "title": "PWAT",
        "kind": "pwat",
    },
    "rh2m": {
        "subdir": "rh2m",
        "prefix": "ecmwf_rh2m_",
        "title": "2m Relative Humidity",
        "kind": "rh2m",
    },
    "rh500": {
        "subdir": "rh500",
        "prefix": "ecmwf_rh500_",
        "title": "500hPa Relative Humidity",
        "kind": "rh500",
    },
    "cloud": {
        "subdir": "cloud",
        "prefix": "ecmwf_cloud_",
        "title": "Total Cloud Cover",
        "kind": "cloud",
    },
}

RAIN_6H_LEVELS = [0.1, 1, 4, 13, 25, 60, 120, 250]
RAIN_6H_COLORS = [
    "#f4f9f0", "#b9e3ad", "#77c96d", "#36a35a",
    "#5d8bd9", "#294cb0", "#b2188f",
]
RAIN_24H_LEVELS = [0.1, 1, 10, 25, 50, 100, 250]
RAIN_24H_COLORS = ["#f7f7f7", "#b7e6b0", "#4daf4a", "#377eb8", "#00008b", "#ff00ff"]

TEMP_LEVELS = [-5, 0, 5, 10, 15, 20, 25, 27, 29, 31, 33, 35]
TEMP_COLORS = [
    "#313695", "#4575b4", "#74add1", "#abd9e9", "#e0f3f8", "#ffffbf",
    "#fee090", "#fdae61", "#f46d43", "#d73027", "#a50026",
]

HEIGHT_FILL_LEVELS = [5760, 5800, 5840, 5880, 5920, 5960]
HEIGHT_FILL_COLORS = ["#d9f0a3", "#ffffbf", "#fee391", "#fec44f", "#fe9929"]

MSLP_LEVELS = [985, 990, 992.5, 995, 997.5, 1000, 1002.5, 1005,
               1007.5, 1010, 1012.5, 1015, 1017.5, 1020, 1022.5,
               1025, 1027.5, 1030]

# 10m 风场 / 24h 阵风统一使用参考图右侧的 15 级风速色阶。
WIND_SPEED_LEVELS = [0.3, 3.4, 8, 10.8, 13.9, 17.2, 20.8, 24.5,
                     28.5, 32.7, 37.2, 41.5, 46.2, 51, 56.1]
WIND_SPEED_LABELS = ["0.3", "3.4", "8", "10.8", "13.9", "17.2", "20.8",
                     "24.5", "28.5", "32.7", "37.2", "41.5", "46.2", "51", "56.1"]
WIND_SPEED_COLORS = [
    "#d6e2ff", "#b5c9ff", "#8eb2ff", "#7f96ff", "#6370f7",
    "#0063ff", "#009696", "#63ff00", "#96ff00", "#c6ff33",
    "#ffff00", "#ffc600", "#ffa000", "#ff7c00",
]
WIND925_LEVELS = [0, 5, 10, 15, 20, 25, 30, 35, 40, 50]
CAPE_LEVELS = [0, 100, 250, 500, 1000, 1500, 2000, 2500, 3000, 4000, 5000]
K_LEVELS = [-10, 0, 10, 15, 20, 25, 30, 35, 40, 45, 50]
PWAT_LEVELS = [0, 5, 10, 15, 20, 25, 30, 35, 40, 50, 60, 70]
RH_LEVELS = [0, 20, 30, 40, 50, 60, 70, 80, 85, 90, 95, 100]
# 2m 湿度：白(<80) -> 浅蓝(80-90) -> 蓝(90-100)
RH_BLUE_LEVELS = [0, 80, 90, 100]
RH_BLUE_COLORS = ["#ffffff", "#a8d8f0", "#4a9fd8"]
RH_BLUE_OVER = "#1f5fa8"
# 500/700hPa 湿度：橙(低) -> 白(60) -> 青/蓝绿(高)
RH_ORANGE_LEVELS = [0, 20, 30, 40, 50, 60, 70, 80, 90, 100]
RH_ORANGE_COLORS = ["#e6550d", "#fd8d3c", "#fdae6b", "#fdd0a2", "#fff7ec",
                    "#d9f0f5", "#a6d9d9", "#5ec4c4", "#2a9d9d"]
RH_ORANGE_OVER = "#127a7a"

# 总云量：0–100% 映射到 0–10 成；色阶参考「Total Cloud Cover」参考图的 4–9 级蓝色渐变。
CLOUD_LEVELS = [40, 50, 60, 70, 80, 90]
CLOUD_LABELS = ["4", "5", "6", "7", "8", "9"]
CLOUD_COLORS = ["#EAFCFC", "#BAF6FC", "#96EAFC", "#78D2FC", "#54AEFC"]
CLOUD_OVER = "#3684FC"

# 500hPa 垂直速度（Pa/s，负值为上升）：本区域量级多在 -0.3~0，色阶按此设置。
OMEGA_LEVELS = [-1.5, -1.3, -1.1, -0.9, -0.7, -0.5, -0.3, -0.1]
# SWEAT 指数色阶（参考图的 250–400）
SWEAT_LEVELS = [250, 275, 300, 325, 350, 375, 400]
# 925hPa 比湿（g/kg）+ 风
SH925_LEVELS = [5, 6, 7, 8, 9, 10, 11, 12, 13, 15, 17, 18]
SH925_COLORS = ["#f7fbff", "#e3f0fa", "#c6dbef", "#9ecae1", "#6baed6",
                "#3182bd", "#41ab5d", "#a1d99b", "#d9f0a3", "#ffffb2",
                "#fd8d3c"]
SWEAT_COLORS = ["#ffff33", "#ffd24d", "#ff9933", "#e31a1c", "#c51b8a", "#9ecae1"]
# 700hPa 水汽通量散度（10^-5 g/(kg s)）：负值为辐合（增湿），正值为辐散（变干）。
MFD_LEVELS = [-60, -45, -30, -15, 0, 15, 30, 45, 60]
MFD_COLORS = ["#2166ac", "#4393c3", "#92c5de", "#d1e5f0", "#f7f7f7",
              "#fddbc7", "#f4a582", "#d6604d"]
OMEGA_COLORS = ["#d7191c", "#ffff33", "#4daf4a", "#2171b5", "#6baed6", "#c6dbef", "#f7fbff"]

# 总览图底部共享色标（按产品 kind 取），与单帧图的色标保持一致。
_OVERVIEW_CBARS = {
    "combined": dict(levels=RAIN_6H_LEVELS, colors=RAIN_6H_COLORS, ticks=RAIN_6H_LEVELS,
                     labels=["0.1", "1", "4", "13", "25", "60", "120", "250"],
                     title="6h rainfall (mm)", extend="max"),
    "t2m": dict(levels=TEMP_LEVELS, colors=TEMP_COLORS, ticks=TEMP_LEVELS,
                labels=[str(x) for x in TEMP_LEVELS],
                title="2m temperature (\u00b0C)", extend="both"),
    "theta_se850": dict(levels=list(range(320, 361, 2)), cmap="RdYlBu_r",
                        ticks=list(range(320, 361, 5)),
                        labels=[str(x) for x in range(320, 361, 5)],
                        title="\u03b8se (K)", extend="both"),
    "vapor925": dict(levels=[0, 5, 10, 15, 20, 25, 30, 35, 40],
                     colors=["#f7fbff", "#deebf7", "#9ecae1", "#6baed6",
                             "#4292c6", "#2171b5", "#08519c", "#238b45"],
                     ticks=[0, 5, 10, 15, 20, 25, 30, 35, 40],
                     labels=[str(x) for x in range(0, 41, 5)],
                     title="vapor flux (g/(cm\u00b7hPa\u00b7s))", extend="both",
                     over="#e31a1c"),
    "showalter": dict(levels=[-6, -5, -4, -3, -2, -1, 0, 1, 2, 3],
                      colors=["#8b0000", "#e31a1c", "#f57c00", "#fdd835", "#ffffa8",
                              "#7bc96f", "#6baed6", "#c6dbef", "#f7fbff"],
                      ticks=list(range(-5, 4)), labels=[str(x) for x in range(-5, 4)],
                      title="Showalter index (\u00b0C)", extend="both"),
    "wind200": dict(levels=[0, 2, 4, 6, 8, 10],
                    colors=["#f7fbff", "#c6dbef", "#6baed6", "#7bc96f", "#fdd835"],
                    ticks=[0, 2, 4, 6, 8, 10], labels=[str(x) for x in range(0, 11, 2)],
                    title="divergence (10\u207b\u2075 s\u207b\u00b9)", extend="max",
                    over="#e31a1c"),
    "mflux_div700": dict(levels=MFD_LEVELS, colors=MFD_COLORS,
                         ticks=MFD_LEVELS, labels=[str(x) for x in MFD_LEVELS],
                         title="moisture flux divergence", extend="both"),
    "mflux_div925": dict(levels=MFD_LEVELS, colors=MFD_COLORS,
                         ticks=MFD_LEVELS, labels=[str(x) for x in MFD_LEVELS],
                         title="moisture flux divergence", extend="both"),
    "sh925": dict(levels=SH925_LEVELS, colors=SH925_COLORS,
                  ticks=SH925_LEVELS, labels=[str(x) for x in SH925_LEVELS],
                  title="specific humidity (g/kg)", extend="both",
                  over="#b30000", under="#ffffff"),
    "sweat": dict(levels=SWEAT_LEVELS, colors=SWEAT_COLORS,
                  ticks=SWEAT_LEVELS, labels=[str(x) for x in SWEAT_LEVELS],
                  title="SWEAT index", extend="both"),
    "shear": dict(levels=[5, 10, 15, 20, 25, 30, 40, 50, 60, 75],
                  colors=["#d9f0a3", "#addd8e", "#ffeda0", "#fed976", "#fd8d3c",
                          "#e31a1c", "#c51b8a", "#f768a1", "#fbb4b9"],
                  ticks=[5, 10, 15, 20, 25, 30, 40, 50, 60, 75],
                  labels=[str(x) for x in [5, 10, 15, 20, 25, 30, 40, 50, 60, 75]],
                  title="wind shear (m/s)", extend="both"),
    "tdiff": dict(levels=[18, 20, 22, 24, 26, 28, 30, 32, 34], cmap="RdYlBu_r",
                  ticks=[18, 20, 22, 24, 26, 28, 30, 32, 34],
                  labels=[str(x) for x in range(18, 35, 2)],
                  title="850-500hPa \u0394T (K)", extend="both"),
    "vort500": dict(levels=[0, 2, 4, 6, 8, 10],
                    colors=["#f7fbff", "#bdd7e7", "#6baed6", "#7bc96f", "#fdd835"],
                    ticks=[0, 2, 4, 6, 8, 10], labels=[str(x) for x in range(0, 11, 2)],
                    title="vorticity (10\u207b\u2075 s\u207b\u00b9)", extend="max",
                    over="#e31a1c", under="#ffffff"),
    "theta_diff": dict(levels=[-24, -16, -8, 0, 8, 16, 24], cmap="RdYlBu_r",
                       ticks=[-24, -16, -8, 0, 8, 16, 24],
                       labels=[str(x) for x in [-24, -16, -8, 0, 8, 16, 24]],
                       title="\u03b8se(850) - \u03b8se(500) (K)", extend="both"),
    "theta_se925": dict(levels=list(range(320, 361, 2)), cmap="RdYlBu_r",
                        ticks=list(range(320, 361, 5)),
                        labels=[str(x) for x in range(320, 361, 5)],
                        title="\u03b8se (K)", extend="both"),
    "rh700": dict(levels=RH_ORANGE_LEVELS, colors=RH_ORANGE_COLORS,
                  ticks=RH_ORANGE_LEVELS, labels=[str(x) for x in RH_ORANGE_LEVELS],
                  title="relative humidity (%)", extend="both", over=RH_ORANGE_OVER),
    "rh850": dict(levels=RH_ORANGE_LEVELS, colors=RH_ORANGE_COLORS,
                  ticks=RH_ORANGE_LEVELS, labels=[str(x) for x in RH_ORANGE_LEVELS],
                  title="relative humidity (%)", extend="both", over=RH_ORANGE_OVER),
    "omega500": dict(levels=OMEGA_LEVELS, colors=OMEGA_COLORS,
                     ticks=OMEGA_LEVELS, labels=["%.1f" % x for x in OMEGA_LEVELS],
                     title="vertical velocity (Pa/s)", extend="both",
                     over="#ffffff", under="#a50026"),
    "h500": dict(levels=HEIGHT_FILL_LEVELS, colors=HEIGHT_FILL_COLORS,
                 ticks=[5800, 5840, 5880, 5920, 5960],
                 labels=["580", "584", "588", "592", "596"],
                 title="500hPa height (dam)", extend="both"),
    "rain24": dict(levels=RAIN_24H_LEVELS, colors=RAIN_24H_COLORS, ticks=RAIN_24H_LEVELS,
                   labels=["0.1", "1", "10", "25", "50", "100", "250"],
                   title="24h rainfall (mm)", extend="max"),
    "mslp": dict(levels=MSLP_LEVELS, cmap="RdYlBu",
                 ticks=[990, 995, 1000, 1005, 1010, 1015, 1020, 1025, 1030],
                 labels=[str(x) for x in range(990, 1031, 5)],
                 title="MSLP (hPa)", extend="both"),
    "wind10": dict(levels=WIND_SPEED_LEVELS, colors=WIND_SPEED_COLORS,
                   ticks=WIND_SPEED_LEVELS, labels=WIND_SPEED_LABELS,
                   title="10m wind (m/s)", extend="both",
                   over="#ff1900", under="#ffffff"),
    "wind925": dict(levels=WIND925_LEVELS, cmap="YlGnBu", ticks=WIND925_LEVELS,
                    labels=[str(x) for x in WIND925_LEVELS],
                    title="925hPa wind (m/s)", extend="max"),
    "wind700": dict(levels=WIND925_LEVELS, cmap="YlGnBu", ticks=WIND925_LEVELS,
                    labels=[str(x) for x in WIND925_LEVELS],
                    title="700hPa wind (m/s)", extend="max"),
    "gust24": dict(levels=WIND_SPEED_LEVELS, colors=WIND_SPEED_COLORS,
                   ticks=WIND_SPEED_LEVELS, labels=WIND_SPEED_LABELS,
                   title="24h gust (m/s)", extend="both",
                   over="#ff1900", under="#ffffff"),
    "cape": dict(levels=CAPE_LEVELS, cmap="YlOrRd",
                 ticks=[0, 500, 1000, 2000, 3000, 4000, 5000],
                 labels=["0", "500", "1000", "2000", "3000", "4000", "5000"],
                 title="CAPE (J/kg)", extend="max"),
    "kindex": dict(levels=K_LEVELS, cmap="Spectral_r", ticks=K_LEVELS,
                   labels=[str(x) for x in K_LEVELS],
                   title="K index (\u00b0C)", extend="both"),
    "pwat": dict(levels=PWAT_LEVELS, cmap="YlGnBu", ticks=PWAT_LEVELS,
                 labels=[str(x) for x in PWAT_LEVELS],
                 title="PWAT (mm)", extend="max"),
    "rh2m": dict(levels=RH_BLUE_LEVELS, colors=RH_BLUE_COLORS,
                 ticks=[80, 90, 100], labels=["80", "90", "100"],
                 title="relative humidity (%)", extend="both", over=RH_BLUE_OVER),
    "rh500": dict(levels=RH_ORANGE_LEVELS, colors=RH_ORANGE_COLORS,
                  ticks=RH_ORANGE_LEVELS, labels=[str(x) for x in RH_ORANGE_LEVELS],
                  title="relative humidity (%)", extend="both", over=RH_ORANGE_OVER),
    "cloud": dict(levels=CLOUD_LEVELS, colors=CLOUD_COLORS, ticks=CLOUD_LEVELS,
                  labels=CLOUD_LABELS, title="total cloud cover (tenths)",
                  extend="max", over=CLOUD_OVER),
}


def _overview_mappable(kind: str):
    """按产品 kind 生成总览图底部色标用的 ScalarMappable。"""
    import matplotlib
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import BoundaryNorm, ListedColormap, Normalize

    spec = _OVERVIEW_CBARS[kind]
    levels = spec["levels"]
    colors = spec.get("colors")
    if colors:
        cmap = ListedColormap(colors)
        if spec.get("over"):
            cmap.set_over(spec["over"])
        if spec.get("under"):
            cmap.set_under(spec["under"])
        norm = BoundaryNorm(levels, cmap.N)
    else:
        cmap = matplotlib.colormaps[spec["cmap"]]
        if spec.get("over") or spec.get("under"):
            cmap = cmap.copy()
            if spec.get("over"):
                cmap.set_over(spec["over"])
            if spec.get("under"):
                cmap.set_under(spec["under"])
        norm = Normalize(vmin=levels[0], vmax=levels[-1])
    sm = ScalarMappable(norm=norm, cmap=cmap)
    sm.set_array([])
    return sm, spec




def log(msg: str) -> None:
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def grid_points(step: float = FINE_STEP, domain: str | None = None):
    d = DOMAINS[domain or DEFAULT_DOMAIN]
    lats = []
    y = d["south"]
    while y <= d["north"] + 1e-9:
        lats.append(round(y, 2))
        y += step
    lons = []
    x = d["west"]
    while x <= d["east"] + 1e-9:
        lons.append(round(x, 2))
        x += step
    return lats, lons


HTTP_CALLS = 0  # 统计本项目发出的 Open-Meteo 请求数，用于核对免费额度


def fetch(url: str, timeout: int = 180) -> bytes:
    global HTTP_CALLS
    HTTP_CALLS += 1
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "application/json",
            "Referer": "https://open-meteo.com/",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def probe_run_state(run: str) -> str:
    """起报场状态：missing（还没出）、partial（只更新到中段）、full（到 +240h）。"""
    params = {
        "latitude": "22",
        "longitude": "114",
        "hourly": "geopotential_height_500hPa",
        "models": "ecmwf_ifs025",
        "forecast_days": "11",
        "run": run,
    }
    url = SINGLE_RUN_URL + "?" + urllib.parse.urlencode(params)
    try:
        raw = fetch(url, timeout=90)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return "missing"
        raise
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, list):
        data = data[0] if data else {}
    values = ((data.get("hourly") or {}).get("geopotential_height_500hPa") or [])
    # 小时序列从起报时刻开始，索引 240 即 +240h。
    if len(values) > 240 and values[240] is not None:
        return "full"
    return "partial"


def probe_run(run: str) -> bool:
    return probe_run_state(run) != "missing"


def latest_run() -> str:
    """选最新且已经更新到 +240h 的 00Z / 12Z 起报场。

    只使用 00Z 与 12Z 两个主时次；ECMWF 新场次刚出时往往只有前面一段数据，
    若直接使用会生成大量空白尾帧，所以这里跳过还没更新完整的场次，
    找不到完整场次时再退回最新的可用场次。
    """
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    block = now.replace(hour=(now.hour // 12) * 12)
    # ECMWF 00Z/12Z 场次发布后还需要数小时才能被 Open-Meteo 完全接入；
    # 太早取会让前几帧其实是上一个场次的数据（图上是新起报、数据偏旧）。
    ready_delay = timedelta(hours=5)
    fallback = ""
    for offset in range(0, 96, 12):
        candidate = block - timedelta(hours=offset)
        run = candidate.strftime("%Y-%m-%dT%H:00")
        if now - candidate < ready_delay:
            log("起报场 %s 刚发布，暂不使用" % run)
            continue
        log("检查起报场 %s（仅 00Z/12Z）" % run)
        state = probe_run_state(run)
        if state == "full":
            log("使用起报场 %s" % run)
            return run
        if state == "partial":
            log("起报场 %s 尚未更新到 +240h，跳过" % run)
            if not fallback:
                fallback = run
    if fallback:
        log("没有完整场次，回退到最新可用起报场 %s（尾部时次可能偏短）" % fallback)
        return fallback
    raise RuntimeError("没有找到可用的 ECMWF IFS 起报场")


CHUNK_POINTS = 120
CHUNK_CACHE = BASE_DIR / "_cache" / "chunks"
RETRY_DELAYS = (5, 10, 20, 30, 45, 60)


def _chunk_cache_path(run: str, domain_name: str, group_no: int,
                      variables: list[str], part: int) -> Path:
    import hashlib

    safe_run = run.replace(":", "").replace("-", "")
    tag = hashlib.md5(",".join(variables).encode("utf-8")).hexdigest()[:8]
    return CHUNK_CACHE / ("%s_%s_g%d_%s_p%d.json"
                          % (safe_run, domain_name, group_no, tag, part))


def _fetch_chunk(run: str, variables: list[str], points: list[tuple[float, float]],
                 domain_name: str, group_no: int, total_groups: int,
                 part: int, parts: int) -> list[dict]:
    cache_path = _chunk_cache_path(run, domain_name, group_no, variables, part)
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, list) and len(cached) == len(points):
                log("%s 变量组 %d 分块 %d 使用本地缓存" % (domain_name, group_no, part))
                return cached
        except (OSError, ValueError):
            pass

    params = {
        "latitude": ",".join("%g" % la for la, _ in points),
        "longitude": ",".join("%g" % lo for _, lo in points),
        "hourly": ",".join(variables),
        "models": "ecmwf_ifs025",
        "forecast_days": "11",
        "timezone": "UTC",
        "wind_speed_unit": "kn",
    }
    query = urllib.parse.urlencode(params, safe=",")
    urls = [
        SINGLE_RUN_URL + "?" + query + "&run=" + urllib.parse.quote(run),
        MAIN_RUN_URL + "?" + query,
        MAIN_RUN_URL + "?" + query,
    ]
    last_error = None
    for attempt, delay in enumerate((*RETRY_DELAYS, None)):
        started = time.time()
        try:
            log("请求 %s 变量组 %d/%d 分块 %d/%d：%d 个变量，%d 个点，第 %d 次"
                % (domain_name, group_no, total_groups, part, parts,
                   len(variables), len(points), attempt + 1))
            raw = fetch(urls[min(attempt, 2)], timeout=300)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, list) or len(data) != len(points):
                raise RuntimeError("变量组 %d 分块 %d 返回网格数量异常" % (group_no, part))
            log("%s 变量组 %d 分块 %d 完成：%.1f KB，%.1fs"
                % (domain_name, group_no, part, len(raw) / 1024, time.time() - started))
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(json.dumps(data), encoding="utf-8")
            except OSError:
                pass
            return data
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            log("%s 变量组 %d 分块 %d 第 %d 次失败：%s"
                % (domain_name, group_no, part, attempt + 1, exc))
            if delay is None:
                break
            time.sleep(20 if "429" in str(exc) else delay)
    raise RuntimeError("%s 变量组 %d 分块 %d 下载失败：%s"
                       % (domain_name, group_no, part, last_error))


def fetch_group(run: str, variables: list[str], group_no: int,
                domain_name: str, total_groups: int) -> list[dict]:
    d = DOMAINS[domain_name]
    lats, lons = grid_points(d["fetch_step"], domain_name)
    points = [(la, lo) for la in lats for lo in lons]
    chunks = [points[i:i + CHUNK_POINTS] for i in range(0, len(points), CHUNK_POINTS)]
    merged: list[dict] = []
    for part, chunk in enumerate(chunks, 1):
        merged.extend(
            _fetch_chunk(run, variables, chunk, domain_name, group_no,
                         total_groups, part, len(chunks))
        )
    return merged


FETCH_WORKERS = max(1, int(os.environ.get("BAMC_FETCH_WORKERS", "3")))


def fetch_grid(run: str, domain_name: str, groups: list[list[str]]) -> dict:
    """并发下载所有（变量组 × 分块）；返回按组顺序合并后的网格。"""
    d = DOMAINS[domain_name]
    lats, lons = grid_points(d["fetch_step"], domain_name)
    points = [(la, lo) for la in lats for lo in lons]
    chunks = [points[i:i + CHUNK_POINTS] for i in range(0, len(points), CHUNK_POINTS)]
    total_groups = len(groups)
    log("请求 ECMWF IFS 网格：%s（%d 组 × %d 块，%d 并发）"
        % (domain_name, total_groups, len(chunks), FETCH_WORKERS))
    started = time.time()

    results: dict[tuple[int, int], list[dict]] = {}
    tasks = []
    for gi, variables in enumerate(groups):
        for part, chunk in enumerate(chunks, 1):
            tasks.append((gi, part, variables, chunk))

    with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(tasks))) as pool:
        futures = {
            pool.submit(_fetch_chunk, run, variables, chunk, domain_name,
                        gi + 1, total_groups, part, len(chunks)): (gi, part)
            for gi, part, variables, chunk in tasks
        }
        for future in as_completed(futures):
            results[futures[future]] = future.result()

    parts: dict[int, list[dict]] = {}
    for gi in range(total_groups):
        merged_group: list[dict] = []
        for part in range(1, len(chunks) + 1):
            merged_group.extend(results[(gi, part)])
        parts[gi] = merged_group

    base = parts[0]
    merged: list[dict] = []
    for i, point in enumerate(base):
        coords = {
            (round(part[i]["latitude"], 4), round(part[i]["longitude"], 4))
            for part in parts.values()
        }
        if len(coords) != 1:
            raise RuntimeError("变量组合并时坐标不一致")
        hourly = {}
        for part in parts.values():
            hourly.update(part[i]["hourly"])
        merged.append(
            {
                "latitude": point["latitude"],
                "longitude": point["longitude"],
                "hourly": hourly,
            }
        )
    log("%s 网格合并完成：%d 个点，%.1fs" % (domain_name, len(merged), time.time() - started))
    log("累计 Open-Meteo 请求数：%d（本轮）" % HTTP_CALLS)
    return {"run": run, "points": merged}


def prepare_grid(data: dict, domain: str | None = None):
    import numpy as np
    from scipy.interpolate import griddata

    d = DOMAINS[domain or DEFAULT_DOMAIN]
    points = data["points"]
    lat = np.asarray([p["latitude"] for p in points], dtype=float)
    lon = np.asarray([p["longitude"] for p in points], dtype=float)
    times = points[0]["hourly"]["time"]
    lats, lons = grid_points(d["fine_step"], domain or DEFAULT_DOMAIN)
    target_lon, target_lat = np.meshgrid(np.asarray(lons), np.asarray(lats))

    def interpolate(values):
        values = np.asarray(values, dtype=float)
        return griddata((lon, lat), values, (target_lon, target_lat), method="linear")

    return {
        "points": points,
        "lat": lat,
        "lon": lon,
        "times": times,
        "target_lon": target_lon,
        "target_lat": target_lat,
        "interpolate": interpolate,
    }


def safe_values(values, idx):
    out = values[idx]
    return float(out) if out is not None else 0.0


def accumulate(points, key: str, idx: int, hours: int):
    total = []
    for p in points:
        vals = p["hourly"][key][max(0, idx - hours + 1):idx + 1] or []
        total.append(sum(float(v) for v in vals if v is not None))
    return total


def maximum_over(points, key: str, idx: int, hours: int):
    values = []
    for p in points:
        vals = [float(v) for v in (p["hourly"][key][max(0, idx - hours + 1):idx + 1] or []) if v is not None]
        values.append(max(vals) if vals else 0.0)
    return values


def saturation_vapor_pressure(t_c):
    """饱和水汽压（hPa），Magnus 公式。"""
    import numpy as np

    t_c = np.clip(np.asarray(t_c, dtype=float), -90.0, 60.0)
    return 6.112 * np.exp(17.67 * t_c / (t_c + 243.5))


def theta_e_850(t_c, td_c, pressure=850.0):
    """假相当位温（K），Bolton 1980；无效格点返回 NaN。"""
    import numpy as np

    t_c = np.asarray(t_c, dtype=float)
    td_c = np.asarray(td_c, dtype=float)
    valid = np.isfinite(t_c) & np.isfinite(td_c) & (t_c > -80) & (td_c > -80)
    t_c = np.where(valid, t_c, 0.0)
    td_c = np.where(valid, np.minimum(td_c, t_c), 0.0)
    tk = t_c + 273.15
    tdk = td_c + 273.15
    e = saturation_vapor_pressure(td_c)
    q = 0.622 * e / np.maximum(pressure - e, 1e-6)
    theta = tk * (1000.0 / pressure) ** 0.2854
    with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
        tlcl = 1.0 / (1.0 / (tdk - 56.0) + np.log(tk / tdk) / 800.0) + 56.0
        theta_e = theta * np.exp((3376.0 / tlcl - 2.54) * q * (1.0 + 0.81 * q))
    return np.where(valid, theta_e, np.nan)


def specific_humidity(t_c, rh, pressure=925.0):
    """比湿（g/kg），由气温和相对湿度计算；无效格点返回 NaN。"""
    import numpy as np

    t_c = np.asarray(t_c, dtype=float)
    rh = np.asarray(rh, dtype=float)
    valid = np.isfinite(t_c) & np.isfinite(rh)
    e = np.clip(np.nan_to_num(rh), 0.0, 100.0) / 100.0 * saturation_vapor_pressure(t_c)
    q = 1000.0 * 0.622 * e / np.maximum(pressure - e, 1e-6)
    return np.where(valid, q, np.nan)


def dewpoint_from_rh(t_c, rh):
    """由气温（°C）和相对湿度（%）反算露点（°C）。"""
    import numpy as np

    t_c = np.clip(np.asarray(t_c, dtype=float), -80.0, 60.0)
    rh = np.clip(np.asarray(rh, dtype=float), 1.0, 100.0)
    es = saturation_vapor_pressure(t_c)
    e = np.maximum(rh / 100.0 * es, 1e-6)
    ln = np.log(e / 6.112)
    return 243.5 * ln / (17.67 - ln)


def theta_e_rh(t_c, rh, pressure=850.0):
    """由气温/相对湿度计算假相当位温（K）。"""
    return theta_e_850(t_c, dewpoint_from_rh(t_c, rh), pressure)


def showalter_index(t850, td850, t500):
    """Showalter 指数（°C）：850hPa 气块抬升到 500hPa 与环境温度之差。"""
    import numpy as np

    te = theta_e_850(t850, td850, 850.0)
    valid = np.isfinite(te)
    te_safe = np.where(valid, te, 300.0)
    lo = np.full_like(te_safe, -90.0)
    hi = np.full_like(te_safe, 60.0)
    for _ in range(45):
        mid = 0.5 * (lo + hi)
        val = theta_e_850(mid, mid, 500.0) - te_safe  # 饱和气块：Td=T
        lo = np.where(val < 0, mid, lo)
        hi = np.where(val < 0, hi, mid)
    result = t500 - 0.5 * (lo + hi)
    return np.where(valid, result, np.nan)


def grid_gradient_terms(u, v, LON, LAT):
    """在 0.25° 目标网格上计算 du/dx、du/dy、dv/dx、dv/dy（u,v 单位 m/s）。"""
    import numpy as np

    earth_r = 6371000.0
    dlat = np.deg2rad(LAT[1, 0] - LAT[0, 0])
    dlon = np.deg2rad(LON[0, 1] - LON[0, 0])
    coslat = np.cos(np.deg2rad(LAT))
    dudx = np.gradient(u, axis=1) / (earth_r * coslat * dlon)
    dudy = np.gradient(u, axis=0) / (earth_r * dlat)
    dvdx = np.gradient(v, axis=1) / (earth_r * coslat * dlon)
    dvdy = np.gradient(v, axis=0) / (earth_r * dlat)
    return dudx, dudy, dvdx, dvdy


def grid_divergence(u, v, LON, LAT):
    """由风场差分计算散度，单位 10⁻⁵ s⁻¹。"""
    dudx, _, _, dvdy = grid_gradient_terms(u, v, LON, LAT)
    return (dudx + dvdy) * 1e5


def grid_vorticity(u, v, LON, LAT):
    """由风场差分计算相对涡度，单位 10⁻⁵ s⁻¹。"""
    _, dudy, dvdx, _ = grid_gradient_terms(u, v, LON, LAT)
    return (dvdx - dudy) * 1e5


def wind_uv(points, speed_key: str, direction_key: str, idx: int):
    import numpy as np

    speed = np.asarray([safe_values(p["hourly"][speed_key], idx) for p in points])
    direction = np.asarray([safe_values(p["hourly"][direction_key], idx) for p in points])
    u = -speed * np.sin(np.deg2rad(direction))
    v = -speed * np.cos(np.deg2rad(direction))
    return u, v


def base_map(ax, ccrs, cfeature, domain: str = DEFAULT_DOMAIN, plain: bool = False):
    import numpy as np

    d = DOMAINS[domain]
    ax.set_extent(
        [d["west"], d["east"], d["south"], d["north"]],
        crs=ccrs.PlateCarree(),
    )
    # 10m 地图包含更完整的海岸线、岛屿、湖泊和省界。
    if not plain:
        ax.add_feature(cfeature.OCEAN.with_scale("10m"), facecolor="#f4f8fb", edgecolor="none", zorder=0)
        ax.add_feature(cfeature.LAND.with_scale("10m"), facecolor="#f5f0e4", edgecolor="none", zorder=0)
    try:
        ax.add_feature(
            cfeature.LAKES.with_scale("10m"),
            facecolor=("none" if plain else "#f4f8fb"), edgecolor="#7e8b93", linewidth=0.25, zorder=1,
        )
    except Exception:
        pass
    ax.add_feature(
        cfeature.BORDERS.with_scale("10m"),
        linewidth=0.55, linestyle=":", edgecolor="#9d978b", zorder=4,
    )
    try:
        ax.add_feature(
            cfeature.STATES.with_scale("50m"),
            linewidth=0.32, edgecolor=("#b45f4d" if plain else "#aaa49a"), zorder=4,
        )
    except Exception:
        pass
    ax.coastlines("10m", linewidth=0.6, color="#4d5a52", zorder=5)

    # 广东省界单独加粗标黄（先画一层暗色底衬，保证浅色底图上仍然清楚）。
    try:
        from cartopy.feature import ShapelyFeature
        from cartopy.io import shapereader

        provinces = shapereader.natural_earth(
            resolution="50m", category="cultural",
            name="admin_1_states_provinces",
        )
        guangdong = []
        for record in shapereader.Reader(provinces).records():
            attrs = record.attributes
            labels = [
                str(attrs.get(key) or "")
                for key in ("name", "name_en", "name_local", "iso_3166_2")
            ]
            if any("guangdong" in label.lower() or label == "CN-GD" for label in labels):
                guangdong.append(record.geometry)
        if guangdong:
            ax.add_feature(
                ShapelyFeature(
                    guangdong, ccrs.PlateCarree(), facecolor="none",
                    edgecolor="#6b5a00", linewidth=4.0, alpha=0.35, zorder=9,
                )
            )
            ax.add_feature(
                ShapelyFeature(
                    guangdong, ccrs.PlateCarree(), facecolor="none",
                    edgecolor="#FFE000", linewidth=2.4, zorder=10,
                )
            )
    except Exception:
        pass

    step = 1 if domain == "sc" else (10 if (d["east"] - d["west"]) > 30 else 5)
    xlocs = np.arange(np.ceil(d["west"] / step) * step, d["east"] + 0.1, step)
    ylocs = np.arange(np.ceil(d["south"] / step) * step, d["north"] + 0.1, step)
    gl = ax.gridlines(
        draw_labels=True, xlocs=xlocs, ylocs=ylocs,
        linewidth=0.35, color="#9aa4ad", linestyle="--", alpha=0.5, zorder=2,
    )
    gl.top_labels = False
    gl.right_labels = False
    gl.xlabel_style = {"size": 8}
    gl.ylabel_style = {"size": 8}
    cities = {
        "Guangzhou": (113.26, 23.13),
        "Hong Kong": (114.17, 22.32),
        "Macau": (113.54, 22.20),
        "Haikou": (110.20, 20.04),
    }
    if domain == "ea":
        cities.update({
            "Beijing": (116.40, 39.90),
            "Shanghai": (121.47, 31.23),
            "Seoul": (126.98, 37.57),
            "Tokyo": (139.69, 35.68),
            "Taipei": (121.56, 25.03),
            "Manila": (120.98, 14.60),
            "Hanoi": (105.85, 21.03),
        })
    for name, (x, y) in cities.items():
        ax.plot(x, y, "o", ms=3, color="#222", transform=ccrs.PlateCarree(), zorder=11)
        ax.text(
            x + 0.06, y + 0.06, name,
            fontsize=6.5, color="#222", transform=ccrs.PlateCarree(), zorder=11,
        )
    return ax


def finish_figure(fig, ax, cf, colorbar_ticks, colorbar_labels, colorbar_title,
                  title: str, valid: datetime, run_dt: datetime, lead: int, out_path: Path):
    fig.text(
        0.065, 0.955, title,
        fontsize=16.5, fontweight="bold", ha="left", va="top",
    )
    fig.text(
        0.955, 0.955, valid.strftime("%Y/%m/%d %H(UTC)"),
        fontsize=11, ha="right", va="top",
    )
    fig.text(
        0.065, 0.923,
        "ECMWF IFS 0.25°",
        fontsize=9.5, color="#555", ha="left", va="top",
    )
    fig.text(
        0.065, 0.032,
        "Init: %s  ·  Lead +%d h" % (run_dt.strftime("%Y-%m-%d %H UTC"), lead),
        fontsize=8, color="#666", ha="left", va="bottom",
    )
    fig.text(
        0.955, 0.032, "www.bamc.top",
        fontsize=11, color="#000000", ha="right", va="bottom",
    )
    cax = fig.add_axes([0.885, 0.16, 0.022, 0.62])
    cb = fig.colorbar(cf, cax=cax, ticks=colorbar_ticks)
    cb.ax.tick_params(labelsize=7.5, length=2)
    cb.set_ticklabels(colorbar_labels)
    cb.set_label(colorbar_title, fontsize=8, labelpad=6)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=140, facecolor="white")
    log("已生成 %s（+%dh，%s）" % (out_path.name, lead, valid.strftime("%Y/%m/%d %H UTC")))


def render_product(data: dict, run_dt: datetime, lead: int, spec: dict, out_path: Path) -> None:
    import cartopy
    cartopy.config["data_dir"] = str(BASE_DIR / ".cartopy")

    import matplotlib
    matplotlib.use("Agg")
    import numpy as np
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    valid = run_dt + timedelta(hours=lead)
    valid_key = valid.strftime("%Y-%m-%dT%H:%M")
    domain = spec.get("domain", DEFAULT_DOMAIN)
    barb_step = 3 if domain == "ea" else 2  # 东亚 1.5°，华南 0.5°（0.25° 网格每 2 格一个）
    barb_slice = (slice(None, None, barb_step), slice(None, None, barb_step))
    grid = prepare_grid(data, domain)
    if valid_key not in grid["times"]:
        raise RuntimeError("网格中缺少有效时间 %s" % valid_key)
    idx = grid["times"].index(valid_key)
    points = grid["points"]
    LON, LAT = grid["target_lon"], grid["target_lat"]
    kind = spec["kind"]

    fig = Figure(figsize=(10, 7.2), dpi=140, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([0.065, 0.075, 0.80, 0.80], projection=ccrs.PlateCarree())
    base_map(ax, ccrs, cfeature, domain, plain=bool(spec.get("plain")))

    if kind == "combined":
        rain = grid["interpolate"](accumulate(points, "precipitation", idx, 6))
        height = grid["interpolate"]([safe_values(p["hourly"]["geopotential_height_500hPa"], idx) for p in points])
        u, v = wind_uv(points, "wind_speed_850hPa", "wind_direction_850hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        cf = ax.contourf(
            LON, LAT, rain, levels=RAIN_6H_LEVELS, colors=RAIN_6H_COLORS,
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, height,
            levels=[lv for lv in np.arange(5640, 5941, 20) if lv != 5880],
            colors="#1b1b1b",
            linewidths=1.15, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=7, fmt=lambda x: f"{x / 10:.0f}", colors="#1b1b1b")

        # 588 位势高度线单独标红，标签放在红线之上；没有 588 线时自动跳过。
        if np.nanmin(height) <= 5880 <= np.nanmax(height):
            cs588 = ax.contour(
                LON, LAT, height, levels=[5880], colors="#d62728",
                linewidths=2.4, transform=ccrs.PlateCarree(), zorder=8,
            )
            ax.clabel(cs588, inline=False, fontsize=8.5, fmt=lambda x: "588", colors="#d62728")

        # 850hPa 风速 >= 24.5 m/s（约 47.62 kn）的风矢标红，其余保持蓝色。
        speed_kn = np.hypot(u, v)
        high_wind = speed_kn >= 47.62
        barb_style = dict(
            transform=ccrs.PlateCarree(), length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        u_barb = u[barb_slice]
        v_barb = v[barb_slice]
        high_barb = high_wind[barb_slice]
        lon_barb = LON[barb_slice]
        lat_barb = LAT[barb_slice]
        ax.barbs(lon_barb, lat_barb,
                 np.ma.masked_where(high_barb, u_barb),
                 np.ma.masked_where(high_barb, v_barb),
                 color="#2847c7", **barb_style)
        ax.barbs(lon_barb, lat_barb,
                 np.ma.masked_where(~high_barb, u_barb),
                 np.ma.masked_where(~high_barb, v_barb),
                 color="#e31a1c", **barb_style)
        finish_figure(
            fig, ax, cf, RAIN_6H_LEVELS,
            ["0.1", "1", "4", "13", "25", "60", "120", "250"],
            "6h rainfall (mm)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "t2m":
        temp = grid["interpolate"]([safe_values(p["hourly"]["temperature_2m"], idx) for p in points])
        cf = ax.contourf(
            LON, LAT, temp, levels=TEMP_LEVELS, colors=TEMP_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, temp, levels=np.arange(0, 36, 2), colors="#7a5b34",
            linewidths=0.55, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%d", colors="#684c2b")
        finish_figure(
            fig, ax, cf, TEMP_LEVELS,
            [str(x) for x in TEMP_LEVELS], "2m temperature (°C)",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "theta_se850":
        if "theta_e_850" in points[0]["hourly"]:
            theta = grid["interpolate"](
                [safe_values(p["hourly"]["theta_e_850"], idx) for p in points])
        else:
            t850 = grid["interpolate"]([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
            d850 = grid["interpolate"]([safe_values(p["hourly"]["dew_point_850hPa"], idx) for p in points])
            theta = theta_e_850(t850, d850, 850.0)
        levels = list(range(320, 361, 2))
        cf = ax.contourf(
            LON, LAT, theta, levels=levels, cmap=matplotlib.colormaps["RdYlBu_r"],
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, theta, levels=list(range(320, 361, 4)), colors="#5a5a5a",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=5,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        u, v = wind_uv(points, "wind_speed_850hPa", "wind_direction_850hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#2b4bd8",
            length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, list(range(320, 361, 5)),
            [str(x) for x in range(320, 361, 5)], "θse (K)",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "vapor925":
        t925 = grid["interpolate"]([safe_values(p["hourly"]["temperature_925hPa"], idx) for p in points])
        r925 = grid["interpolate"]([safe_values(p["hourly"]["relative_humidity_925hPa"], idx) for p in points])
        q = specific_humidity(t925, r925, 925.0)
        u, v = wind_uv(points, "wind_speed_925hPa", "wind_direction_925hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        speed_ms = np.hypot(u, v) * 0.514444
        flux = q * speed_ms / 9.8
        f_levels = [0, 5, 10, 15, 20, 25, 30, 35, 40]
        f_colors = ["#f7fbff", "#deebf7", "#9ecae1", "#6baed6",
                    "#4292c6", "#2171b5", "#08519c", "#238b45"]
        cf = ax.contourf(
            LON, LAT, flux, levels=f_levels, colors=f_colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#e31a1c")
        cs = ax.contour(
            LON, LAT, flux, levels=list(range(10, 41, 5)), colors="#3b3b3b",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=5,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#333333",
            length=5.8, linewidth=0.35,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, f_levels, [str(x) for x in f_levels], "vapor flux (g/(cm·hPa·s))",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "showalter":
        t850 = grid["interpolate"]([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
        td850 = grid["interpolate"]([safe_values(p["hourly"]["dew_point_850hPa"], idx) for p in points])
        t500 = grid["interpolate"]([safe_values(p["hourly"]["temperature_500hPa"], idx) for p in points])
        si = showalter_index(t850, td850, t500)
        levels = [-6, -5, -4, -3, -2, -1, 0, 1, 2, 3]
        colors = ["#8b0000", "#e31a1c", "#f57c00", "#fdd835", "#ffffa8",
                  "#7bc96f", "#6baed6", "#c6dbef", "#f7fbff"]
        cf = ax.contourf(
            LON, LAT, si, levels=levels, colors=colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, si, levels=list(range(-6, 4)), colors="#555555",
            linewidths=0.35, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        finish_figure(
            fig, ax, cf, list(range(-5, 4)),
            [str(x) for x in range(-5, 4)], "Showalter index (°C)",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "wind200":
        u, v = wind_uv(points, "wind_speed_200hPa", "wind_direction_200hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        if "divergence_200hPa" in points[0]["hourly"]:
            div = grid["interpolate"](
                [safe_values(p["hourly"]["divergence_200hPa"], idx) for p in points])
        else:
            div = grid_divergence(u * 0.514444, v * 0.514444, LON, LAT)
        levels = [0, 2, 4, 6, 8, 10]
        colors = ["#f7fbff", "#c6dbef", "#6baed6", "#7bc96f", "#fdd835"]
        cf = ax.contourf(
            LON, LAT, div, levels=levels, colors=colors,
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#e31a1c")
        ax.streamplot(
            LON, LAT, u * 0.514444, v * 0.514444, color="#333333",
            linewidth=0.45, arrowsize=0.6, density=1.6,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        finish_figure(
            fig, ax, cf, levels, [str(x) for x in levels],
            "divergence (10⁻⁵ s⁻¹)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind in ("mflux_div700", "mflux_div925"):
        level = 700.0 if kind == "mflux_div700" else 925.0
        tag = "700" if kind == "mflux_div700" else "925"
        t700 = grid["interpolate"](
            [safe_values(p["hourly"]["temperature_%shPa" % tag], idx) for p in points])
        r700 = grid["interpolate"](
            [safe_values(p["hourly"]["relative_humidity_%shPa" % tag], idx) for p in points])
        u, v = wind_uv(points, "wind_speed_%shPa" % tag, "wind_direction_%shPa" % tag, idx)
        u = grid["interpolate"](u) * 0.514444
        v = grid["interpolate"](v) * 0.514444
        q = specific_humidity(t700, r700, level)  # g/kg
        dudx, _, _, dvdy = grid_gradient_terms(q * u, q * v, LON, LAT)
        from scipy.ndimage import gaussian_filter
        mfd = gaussian_filter((dudx + dvdy) * 1e5, 1.0)
        cf = ax.contourf(
            LON, LAT, mfd, levels=MFD_LEVELS, colors=MFD_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, mfd, levels=MFD_LEVELS[1:-1], colors="#4a4a4a",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#333333",
            length=5.4, linewidth=0.35,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, MFD_LEVELS, [str(x) for x in MFD_LEVELS],
            "moisture flux divergence (10\u207b\u2075 g\u00b7kg\u207b\u00b9\u00b7s\u207b\u00b9)",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "sh925":
        t925 = grid["interpolate"]([safe_values(p["hourly"]["temperature_925hPa"], idx) for p in points])
        r925 = grid["interpolate"]([safe_values(p["hourly"]["relative_humidity_925hPa"], idx) for p in points])
        q = specific_humidity(t925, r925, 925.0)
        u, v = wind_uv(points, "wind_speed_925hPa", "wind_direction_925hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        cf = ax.contourf(
            LON, LAT, q, levels=SH925_LEVELS, colors=SH925_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#b30000")
        cf.cmap.set_under("#ffffff")
        cs = ax.contour(
            LON, LAT, q, levels=SH925_LEVELS[1:-1], colors="#4a4a4a",
            linewidths=0.35, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#2b4bd8",
            length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, SH925_LEVELS, [str(x) for x in SH925_LEVELS],
            "specific humidity (g/kg)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "sweat":
        t850 = grid["interpolate"]([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
        td850 = grid["interpolate"]([safe_values(p["hourly"]["dew_point_850hPa"], idx) for p in points])
        t500 = grid["interpolate"]([safe_values(p["hourly"]["temperature_500hPa"], idx) for p in points])
        u850, v850 = wind_uv(points, "wind_speed_850hPa", "wind_direction_850hPa", idx)
        u850 = grid["interpolate"](u850)
        v850 = grid["interpolate"](v850)
        u500, v500 = wind_uv(points, "wind_speed_500hPa", "wind_direction_500hPa", idx)
        u500 = grid["interpolate"](u500)
        v500 = grid["interpolate"](v500)
        spd850 = np.hypot(u850, v850)
        dir850 = (270.0 - np.degrees(np.arctan2(v850, u850))) % 360.0
        spd500 = np.hypot(u500, v500)
        dir500 = (270.0 - np.degrees(np.arctan2(v500, u500))) % 360.0
        tt = t850 + td850 - 2.0 * t500
        term1 = np.where(td850 > 0, 12.0 * td850, 0.0)
        term2 = np.where(tt > 49, 20.0 * (tt - 49.0), 0.0)
        shear_ok = ((dir850 >= 130) & (dir850 <= 250) & (dir500 >= 210)
                    & (dir500 <= 310) & ((dir500 - dir850) > 0))
        s_term = np.where(shear_ok, np.sin(np.deg2rad(dir500 - dir850)), 0.0)
        sweat = (term1 + term2 + 2.0 * spd850 + spd500 + 125.0 * (s_term + 0.2))
        cf = ax.contourf(
            LON, LAT, sweat, levels=SWEAT_LEVELS, colors=SWEAT_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#08306b")
        cf.cmap.set_under("#ffffff")
        cs = ax.contour(
            LON, LAT, sweat, levels=SWEAT_LEVELS[1:-1], colors="#4a4a4a",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        finish_figure(
            fig, ax, cf, SWEAT_LEVELS, [str(x) for x in SWEAT_LEVELS],
            "SWEAT index", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "shear":
        u500, v500 = wind_uv(points, "wind_speed_500hPa", "wind_direction_500hPa", idx)
        u925, v925 = wind_uv(points, "wind_speed_925hPa", "wind_direction_925hPa", idx)
        u500 = grid["interpolate"](u500)
        v500 = grid["interpolate"](v500)
        u925 = grid["interpolate"](u925)
        v925 = grid["interpolate"](v925)
        shear = np.hypot((u500 - u925) * 0.514444, (v500 - v925) * 0.514444)
        levels = [5, 10, 15, 20, 25, 30, 40, 50, 60, 75]
        colors = ["#d9f0a3", "#addd8e", "#ffeda0", "#fed976", "#fd8d3c",
                  "#e31a1c", "#c51b8a", "#f768a1", "#fbb4b9"]
        cf = ax.contourf(
            LON, LAT, shear, levels=levels, colors=colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, shear, levels=levels, colors="#3f6fb5",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        finish_figure(
            fig, ax, cf, levels, [str(x) for x in levels],
            "wind shear (m/s)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "tdiff":
        t850 = grid["interpolate"]([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
        t500 = grid["interpolate"]([safe_values(p["hourly"]["temperature_500hPa"], idx) for p in points])
        diff = t850 - t500
        levels = [18, 20, 22, 24, 26, 28, 30, 32, 34]
        cmap = matplotlib.colormaps["RdYlBu_r"]
        colors = [cmap(v) for v in np.linspace(0.05, 0.95, len(levels) - 1)]
        cf = ax.contourf(
            LON, LAT, diff, levels=levels, colors=colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, diff, levels=levels[1:-1], colors="#4a4a4a",
            linewidths=0.35, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        finish_figure(
            fig, ax, cf, levels, [str(x) for x in levels],
            "850-500hPa ΔT (K)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "vort500":
        u, v = wind_uv(points, "wind_speed_500hPa", "wind_direction_500hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        if "vorticity_500hPa" in points[0]["hourly"]:
            vo = grid["interpolate"](
                [safe_values(p["hourly"]["vorticity_500hPa"], idx) for p in points])
        else:
            vo = grid_vorticity(u * 0.514444, v * 0.514444, LON, LAT)
        levels = [0, 2, 4, 6, 8, 10]
        colors = ["#f7fbff", "#bdd7e7", "#6baed6", "#7bc96f", "#fdd835"]
        cf = ax.contourf(
            LON, LAT, vo, levels=levels, colors=colors,
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#e31a1c")
        cf.cmap.set_under("#ffffff")
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#555555",
            length=5.4, linewidth=0.35,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, levels, [str(x) for x in levels],
            "vorticity (10⁻⁵ s⁻¹)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "theta_diff":
        t500 = grid["interpolate"]([safe_values(p["hourly"]["temperature_500hPa"], idx) for p in points])
        r500 = grid["interpolate"]([safe_values(p["hourly"]["relative_humidity_500hPa"], idx) for p in points])
        t850 = grid["interpolate"]([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
        r850 = grid["interpolate"]([safe_values(p["hourly"]["relative_humidity_850hPa"], idx) for p in points])
        diff = theta_e_rh(t500, r500, 500.0) - theta_e_rh(t850, r850, 850.0)
        levels = [-24, -16, -8, 0, 8, 16, 24]
        cmap = matplotlib.colormaps["RdYlBu_r"]
        colors = [cmap(v) for v in np.linspace(0.05, 0.95, len(levels) - 1)]
        cf = ax.contourf(
            LON, LAT, diff, levels=levels, colors=colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, diff, levels=levels[1:-1], colors="#4a4a4a",
            linewidths=0.35, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        finish_figure(
            fig, ax, cf, levels, [str(x) for x in levels],
            "θse(500) - θse(850) (K)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "theta_se925":
        t925 = grid["interpolate"]([safe_values(p["hourly"]["temperature_925hPa"], idx) for p in points])
        r925 = grid["interpolate"]([safe_values(p["hourly"]["relative_humidity_925hPa"], idx) for p in points])
        theta = theta_e_rh(t925, r925, 925.0)
        levels = list(range(320, 361, 2))
        cf = ax.contourf(
            LON, LAT, theta, levels=levels, cmap=matplotlib.colormaps["RdYlBu_r"],
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, theta, levels=list(range(320, 361, 4)), colors="#5a5a5a",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=5,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d")
        u, v = wind_uv(points, "wind_speed_925hPa", "wind_direction_925hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#2b4bd8",
            length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, list(range(320, 361, 5)),
            [str(x) for x in range(320, 361, 5)], "\u03b8se (K)",
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind in ("rh700", "rh850"):
        rh = grid["interpolate"](
            [safe_values(p["hourly"]["relative_humidity_%shPa" % ("700" if kind == "rh700" else "850")], idx) for p in points])
        cf = ax.contourf(
            LON, LAT, rh, levels=RH_ORANGE_LEVELS, colors=RH_ORANGE_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over(RH_ORANGE_OVER)
        cs = ax.contour(
            LON, LAT, rh, levels=[50, 70, 80, 90, 95],
            colors="#4a4a4a", linewidths=0.45,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%d", colors="#4a4a4a")
        finish_figure(
            fig, ax, cf, RH_ORANGE_LEVELS, [str(x) for x in RH_ORANGE_LEVELS],
            "relative humidity (%)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "omega500":
        omega = grid["interpolate"](
            [safe_values(p["hourly"]["vertical_velocity_500hPa"], idx) for p in points])
        cf = ax.contourf(
            LON, LAT, omega, levels=OMEGA_LEVELS, colors=OMEGA_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#ffffff")
        cf.cmap.set_under("#a50026")
        cs = ax.contour(
            LON, LAT, omega, levels=OMEGA_LEVELS[1:-1], colors="#4a4a4a",
            linewidths=0.4, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%.1f")
        u, v = wind_uv(points, "wind_speed_500hPa", "wind_direction_500hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#555555",
            length=5.4, linewidth=0.35,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, OMEGA_LEVELS, ["%.1f" % x for x in OMEGA_LEVELS],
            "vertical velocity (Pa/s)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "h500":
        height = grid["interpolate"]([safe_values(p["hourly"]["geopotential_height_500hPa"], idx) for p in points])
        u, v = wind_uv(points, "wind_speed_500hPa", "wind_direction_500hPa", idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        cf = ax.contourf(
            LON, LAT, height, levels=HEIGHT_FILL_LEVELS, colors=HEIGHT_FILL_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, height, levels=np.arange(5700, 6001, 20), colors="#1b1b1b",
            linewidths=1.0, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=7, fmt=lambda x: f"{x / 10:.0f}", colors="#1b1b1b")
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#14a3b8",
            length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, [5800, 5840, 5880, 5920, 5960],
            ["580", "584", "588", "592", "596"],
            "500hPa height (dam)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "rain24":
        rain = grid["interpolate"](accumulate(points, "precipitation", idx, 24))
        cf = ax.contourf(
            LON, LAT, rain, levels=RAIN_24H_LEVELS, colors=RAIN_24H_COLORS,
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, rain, levels=[1, 10, 25, 50, 100], colors="#385a3b",
            linewidths=0.55, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%g", colors="#244426")
        finish_figure(
            fig, ax, cf, RAIN_24H_LEVELS,
            ["0.1", "1", "10", "25", "50", "100", "250"],
            "24h rainfall (mm)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "mslp":
        pressure = grid["interpolate"]([safe_values(p["hourly"]["pressure_msl"], idx) for p in points])
        cf = ax.contourf(
            LON, LAT, pressure, levels=MSLP_LEVELS, cmap="RdYlBu",
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, pressure, levels=MSLP_LEVELS, colors="#2a2a2a",
            linewidths=0.7, transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%g", colors="#222222")
        finish_figure(
            fig, ax, cf, [990, 995, 1000, 1005, 1010, 1015, 1020, 1025, 1030],
            ["990", "995", "1000", "1005", "1010", "1015", "1020", "1025", "1030"],
            "MSLP (hPa)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind in ("wind10", "wind925", "wind700"):
        if kind == "wind10":
            speed_key, dir_key = "wind_speed_10m", "wind_direction_10m"
            levels, labels, unit = WIND_SPEED_LEVELS, WIND_SPEED_LABELS, "10m wind (m/s)"
        elif kind == "wind925":
            speed_key, dir_key = "wind_speed_925hPa", "wind_direction_925hPa"
            levels, labels, unit = WIND925_LEVELS, [str(x) for x in WIND925_LEVELS], "925hPa wind (m/s)"
        else:
            speed_key, dir_key = "wind_speed_700hPa", "wind_direction_700hPa"
            levels, labels, unit = WIND925_LEVELS, [str(x) for x in WIND925_LEVELS], "700hPa wind (m/s)"
        speed_kn = np.asarray([safe_values(p["hourly"][speed_key], idx) for p in points])
        speed_ms = grid["interpolate"](speed_kn * 0.514444)
        u, v = wind_uv(points, speed_key, dir_key, idx)
        u = grid["interpolate"](u)
        v = grid["interpolate"](v)
        if kind == "wind10":
            cf = ax.contourf(
                LON, LAT, speed_ms, levels=levels, colors=WIND_SPEED_COLORS,
                extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
            )
            cf.cmap.set_over("#ff1900")
            cf.cmap.set_under("#ffffff")
        else:
            cf = ax.contourf(
                LON, LAT, speed_ms, levels=levels, cmap="YlGnBu",
                extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
            )
        ax.barbs(
            LON[barb_slice], LAT[barb_slice], u[barb_slice], v[barb_slice],
            transform=ccrs.PlateCarree(), color="#08306b",
            length=5.8, linewidth=0.38,
            barb_increments={"half": 5, "full": 10, "flag": 50}, zorder=7,
        )
        finish_figure(
            fig, ax, cf, levels, labels, unit,
            spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "gust24":
        gust_kn = np.asarray(maximum_over(points, "wind_gusts_10m", idx, 24))
        gust = grid["interpolate"](gust_kn * 0.514444)
        cf = ax.contourf(
            LON, LAT, gust, levels=WIND_SPEED_LEVELS, colors=WIND_SPEED_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over("#ff1900")
        cf.cmap.set_under("#ffffff")
        finish_figure(
            fig, ax, cf, WIND_SPEED_LEVELS, WIND_SPEED_LABELS,
            "24h gust (m/s)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "cape":
        cape = grid["interpolate"]([safe_values(p["hourly"]["cape"], idx) for p in points])
        cf = ax.contourf(
            LON, LAT, cape, levels=CAPE_LEVELS, cmap="YlOrRd",
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, cape, levels=[250, 500, 1000, 2000, 3000, 4000],
            colors="#5a2b16", linewidths=0.45,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=5.5, fmt="%d", colors="#4a220f")
        finish_figure(
            fig, ax, cf, CAPE_LEVELS, [str(x) for x in CAPE_LEVELS],
            "CAPE (J/kg)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "kindex":
        t850 = np.asarray([safe_values(p["hourly"]["temperature_850hPa"], idx) for p in points])
        td850 = np.asarray([safe_values(p["hourly"]["dew_point_850hPa"], idx) for p in points])
        t700 = np.asarray([safe_values(p["hourly"]["temperature_700hPa"], idx) for p in points])
        td700 = np.asarray([safe_values(p["hourly"]["dew_point_700hPa"], idx) for p in points])
        t500 = np.asarray([safe_values(p["hourly"]["temperature_500hPa"], idx) for p in points])
        k_index = (t850 - t500) + td850 - (t700 - td700)
        k_index = grid["interpolate"](k_index)
        cf = ax.contourf(
            LON, LAT, k_index, levels=K_LEVELS, cmap="Spectral_r",
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, k_index, levels=[20, 25, 30, 35, 40],
            colors="#3b2a26", linewidths=0.5,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%d", colors="#2c1f1c")
        finish_figure(
            fig, ax, cf, K_LEVELS, [str(x) for x in K_LEVELS],
            "K index (°C)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "pwat":
        pwat = grid["interpolate"](
            [safe_values(p["hourly"]["total_column_integrated_water_vapour"], idx) for p in points]
        )
        cf = ax.contourf(
            LON, LAT, pwat, levels=PWAT_LEVELS, cmap="YlGnBu",
            extend="max", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cs = ax.contour(
            LON, LAT, pwat, levels=[20, 30, 40, 50, 60],
            colors="#174f5c", linewidths=0.5,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%d", colors="#123f49")
        finish_figure(
            fig, ax, cf, PWAT_LEVELS, [str(x) for x in PWAT_LEVELS],
            "PWAT (mm)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind in ("rh2m", "rh500"):
        key = "relative_humidity_2m" if kind == "rh2m" else "relative_humidity_500hPa"
        rh = grid["interpolate"]([safe_values(p["hourly"][key], idx) for p in points])
        if kind == "rh2m":
            levels, colors = RH_BLUE_LEVELS, RH_BLUE_COLORS
            over, line_color = RH_BLUE_OVER, "#1f5fa8"
            ticks, labels = [80, 90, 100], ["80", "90", "100"]
        else:
            levels, colors = RH_ORANGE_LEVELS, RH_ORANGE_COLORS
            over, line_color = RH_ORANGE_OVER, "#4a4a4a"
            ticks = RH_ORANGE_LEVELS
            labels = [str(x) for x in RH_ORANGE_LEVELS]
        cf = ax.contourf(
            LON, LAT, rh, levels=levels, colors=colors,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_over(over)
        cs = ax.contour(
            LON, LAT, rh, levels=[50, 70, 80, 90, 95],
            colors=line_color, linewidths=0.45,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt="%d", colors=line_color)
        finish_figure(
            fig, ax, cf, ticks, labels,
            "relative humidity (%)", spec["title"], valid, run_dt, lead, out_path,
        )

    elif kind == "cloud":
        cloud = grid["interpolate"](
            [safe_values(p["hourly"]["cloud_cover"], idx) for p in points]
        )
        cf = ax.contourf(
            LON, LAT, cloud, levels=CLOUD_LEVELS, colors=CLOUD_COLORS,
            extend="both", transform=ccrs.PlateCarree(), zorder=2, antialiased=True,
        )
        cf.cmap.set_under("#ffffff")
        cf.cmap.set_over(CLOUD_OVER)
        cs = ax.contour(
            LON, LAT, cloud, levels=[40, 50, 60, 70, 80, 90],
            colors="#2f5bd0", linewidths=0.55,
            transform=ccrs.PlateCarree(), zorder=6,
        )
        ax.clabel(cs, inline=True, fontsize=6, fmt=lambda x: f"{x / 10:.0f}", colors="#1b3fa8")
        finish_figure(
            fig, ax, cf, CLOUD_LEVELS, CLOUD_LABELS,
            "total cloud cover (tenths)", spec["title"], valid, run_dt, lead, out_path,
        )


_RENDER_STATE: dict = {"grid_path": "", "grids": {}}
_RENDER_LOCK = threading.Lock()


def _render_worker_init(grid_path: str) -> None:
    _RENDER_STATE["grid_path"] = grid_path
    _RENDER_STATE["grids"] = {}


def _render_domain(domain: str) -> dict:
    grids = _RENDER_STATE["grids"]
    if domain not in grids:
        with _RENDER_LOCK:
            if domain not in grids:
                loaded = json.loads(Path(_RENDER_STATE["grid_path"]).read_text(encoding="utf-8"))
                grids[domain] = loaded[domain]
    return grids[domain]


def _render_product_job(product_id: str, run_iso: str, out_dir_str: str) -> str:
    """子进程任务：渲染一个产品的全部时次。"""
    spec = PRODUCTS[product_id]
    domain = spec.get("domain", DEFAULT_DOMAIN)
    data = _render_domain(domain)
    run_dt = datetime.fromisoformat(run_iso)
    out_dir = Path(out_dir_str)
    subdir = out_dir / spec["subdir"]
    for lead in LEADS:
        valid = run_dt + timedelta(hours=lead)
        name = spec["prefix"] + valid.strftime("%Y%m%d%H") + ".png"
        render_product(data, run_dt, lead, spec, subdir / name)
    return product_id


def make_overview(run_dt: datetime, spec: dict, subdir: Path, out_path: Path) -> Path | None:
    """把一个产品的 +24h…+240h（每 12h）单帧拼成一张总览，底部放共享色标。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.image as mpimg
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    panels = []
    for step in OVERVIEW_STEPS:
        valid = run_dt + timedelta(hours=step)
        path = subdir / (spec["prefix"] + valid.strftime("%Y%m%d%H") + ".png")
        if path.exists():
            panels.append((step, path))
    if not panels:
        log("总览：没有可用的单帧图（%s）" % spec["subdir"])
        return None

    kind = spec["kind"]
    if kind not in _OVERVIEW_CBARS:
        log("总览：%s 没有定义色标，跳过" % kind)
        return None
    sm, cbar = _overview_mappable(kind)

    first = mpimg.imread(panels[0][1])
    h, w = first.shape[:2]
    x0, x1 = int(0.065 * w) + 3, int(0.865 * w) - 1
    y0, y1 = int((1 - 0.875) * h), int((1 - 0.075) * h)

    fig = Figure(figsize=(13.2, 10.2), dpi=150, facecolor="white")
    FigureCanvasAgg(fig)
    fig.text(0.035, 0.985, spec["title"], fontsize=15, fontweight="bold",
             ha="left", va="top")
    fig.text(0.975, 0.985,
             "%s UTC  ·  +%dh–+%dh  ·  %d frames"
             % (run_dt.strftime("%Y-%m-%d %H"), OVERVIEW_STEPS[0],
                OVERVIEW_STEPS[-1], len(panels)),
             fontsize=10.5, ha="right", va="top")
    fig.text(0.035, 0.955, "ECMWF IFS 0.25°",
             fontsize=9, color="#555", ha="left", va="top")

    cols, rows = 5, 4
    left, right = 0.035, 0.975
    gap, row_gap = 0.012, 0.022
    top_y = 0.91
    aspect = (x1 - x0) / (y1 - y0)
    slot = (right - left - gap * (cols - 1)) / cols
    max_h = (top_y - 0.16 - row_gap * (rows - 1)) / rows
    height = min(slot * (13.2 / 10.2) / aspect, max_h)
    width = height * (10.2 / 13.2) * aspect
    grid_w = cols * width + (cols - 1) * gap
    x_start = left + (right - left - grid_w) / 2
    for index, (step, path) in enumerate(panels[: cols * rows]):
        row, col = divmod(index, cols)
        y = top_y - (row + 1) * height - row * row_gap
        ax = fig.add_axes([x_start + col * (width + gap), y, width, height])
        ax.imshow(mpimg.imread(path)[y0:y1, x0:x1])
        ax.set_axis_off()
        ax.set_title("+%dh" % step, fontsize=9.5, loc="left", pad=2, color="#111111")

    cax = fig.add_axes([0.28, 0.075, 0.44, 0.012])
    cb = fig.colorbar(sm, cax=cax, orientation="horizontal",
                      ticks=cbar["ticks"], extend=cbar.get("extend", "neither"))
    cb.ax.tick_params(labelsize=8, length=2)
    cb.set_ticklabels(cbar["labels"])
    cb.set_label(cbar["title"], fontsize=8, labelpad=3)

    fig.text(0.975, 0.015, "www.bamc.top", fontsize=10, ha="right", va="bottom")
    fig.text(0.035, 0.015, "Init: %s UTC" % run_dt.strftime("%Y-%m-%d %H"),
             fontsize=7.5, color="#666", ha="left", va="bottom")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, facecolor="white")
    fig.clf()
    log("总览图 → %s" % out_path.name)
    return out_path


def main() -> None:
    ap = argparse.ArgumentParser(description="生成华南 ECMWF IFS 预报图")
    ap.add_argument("--run", default="", help="起报场，例如 2026-10-20T00:00")
    ap.add_argument("--input", default="", help="已有网格 JSON（调试/避免重复下载）")
    ap.add_argument("--out", default=str(OUT_DIR), help="输出目录")
    ap.add_argument(
        "--products",
        default=",".join(PRODUCTS),
        help="要生成的产品，逗号分隔",
    )
    ap.add_argument(
        "--jobs", type=int, default=0,
        help="并行渲染进程数；0=自动（min(4, CPU-1)），1=单进程",
    )
    ap.add_argument(
        "--source", choices=("openmeteo",), default="openmeteo",
        help="数据源：只支持 openmeteo（ECMWF Open Data 已移除）",
    )
    ap.add_argument("--overview-only", action="store_true",
                    help="不下载/不重绘，只用已有单帧图重做总览并更新 manifest")
    ap.add_argument("--no-overview", action="store_true", help="不生成总览图")
    args = ap.parse_args()

    run = args.run or latest_run()
    run_dt = datetime.strptime(run, "%Y-%m-%dT%H:%M").replace(tzinfo=UTC)
    out_dir = Path(args.out)
    selected = [x.strip() for x in args.products.split(",") if x.strip()]
    unknown = [x for x in selected if x not in PRODUCTS]
    if unknown:
        raise SystemExit("未知产品：%s" % ", ".join(unknown))

    if args.overview_only:
        stamp = run_dt.strftime("%Y%m%d%H")
        for product_id in selected:
            spec = PRODUCTS[product_id]
            subdir = out_dir / spec["subdir"]
            manifest_path = subdir / "manifest.json"
            if not manifest_path.is_file():
                log("跳过 %s：没有 manifest" % product_id)
                continue
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            run_text = data.get("run") or run_dt.strftime("%Y-%m-%d %H:%M UTC")
            overview = make_overview(
                run_dt, spec, subdir, subdir / ("overview_%s.png" % stamp))
            if overview is not None:
                data["overview"] = overview.name
                manifest_path.write_text(
                    json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                log("已更新 %s（overview，run %s）" % (manifest_path, run_text))
        return

    required_domains = {PRODUCTS[p].get("domain", DEFAULT_DOMAIN) for p in selected}
    # 新增产品专用变量单独成组，只有请求这些产品时才多拿，避免影响原有产品的取数。
    extra_sc_group = []
    extra_vars = []
    if any(p in selected for p in ("rh700", "omega500")):
        extra_vars += ["relative_humidity_700hPa", "vertical_velocity_500hPa"]
    if any(p in selected for p in ("mflux_div700", "wind700")):
        extra_vars += ["wind_speed_700hPa", "wind_direction_700hPa"]
    if extra_vars:
        extra_sc_group = [extra_vars]
    groups_by_domain = {"sc": VAR_GROUPS + extra_sc_group, "ea": EA_VAR_GROUPS}
    data_by_domain: dict[str, dict] = {}
    grid_path: Path | None = None

    if args.input:
        loaded = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and "sc" in loaded and "ea" in loaded:
            data_by_domain = loaded
            grid_path = Path(args.input)
            log("使用已有双区域网格：%s" % args.input)
        else:
            if isinstance(loaded, list):
                loaded = {"run": run, "points": loaded}
            if required_domains != {"sc"}:
                raise SystemExit("该输入只包含单区域数据，请提供包含 sc/ea 的 JSON")
            data_by_domain["sc"] = loaded
            log("使用已有网格：%s（%d 点）" % (args.input, len(loaded["points"])))
    else:
        for domain_name in sorted(required_domains):
            data_by_domain[domain_name] = fetch_grid(
                run, domain_name, groups_by_domain[domain_name]
            )

    cpu = os.cpu_count() or 4
    jobs = args.jobs if args.jobs > 0 else max(1, min(4, cpu - 1))
    jobs = max(1, min(jobs, len(selected)))
    mode = os.environ.get("BAMC_RENDER_MODE", "auto").strip().lower()  # auto|process|thread|serial
    if jobs <= 1:
        mode = "serial"

    generated = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M HKT")

    tmp_grid: Path | None = None

    def render_serial() -> None:
        for product_id in selected:
            spec = PRODUCTS[product_id]
            domain_name = spec.get("domain", DEFAULT_DOMAIN)
            data = data_by_domain[domain_name]
            subdir = out_dir / spec["subdir"]
            for lead in LEADS:
                valid = run_dt + timedelta(hours=lead)
                name = spec["prefix"] + valid.strftime("%Y%m%d%H") + ".png"
                render_product(data, run_dt, lead, spec, subdir / name)

    def prepare_grid_file() -> Path:
        nonlocal grid_path, tmp_grid
        if grid_path is None:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp_grid = out_dir / ".grids.json"
            log("写入临时网格供并行渲染：%s" % tmp_grid)
            tmp_grid.write_text(json.dumps(data_by_domain), encoding="utf-8")
            grid_path = tmp_grid
        return Path(grid_path)

    def run_tasks(pool) -> None:
        list(pool.map(
            _render_product_job,
            selected,
            [run_dt.isoformat()] * len(selected),
            [str(out_dir)] * len(selected),
        ))

    rendered = False
    try:
        if mode in ("auto", "process"):
            path = prepare_grid_file()
            log("并行渲染（进程）：%d 个进程，%d 个产品" % (jobs, len(selected)))
            try:
                with ProcessPoolExecutor(
                    max_workers=jobs,
                    initializer=_render_worker_init,
                    initargs=(str(path),),
                ) as pool:
                    run_tasks(pool)
                rendered = True
            except (PermissionError, OSError) as exc:
                log("多进程不可用（%s），改用线程" % exc)
                mode = "thread"

        if not rendered and mode in ("auto", "thread"):
            path = prepare_grid_file()
            log("并行渲染（线程）：%d 个线程，%d 个产品" % (jobs, len(selected)))
            _render_worker_init(str(path))
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                run_tasks(pool)
            rendered = True
    finally:
        if tmp_grid is not None and tmp_grid.exists():
            try:
                tmp_grid.unlink()
            except OSError:
                pass

    if not rendered:
        log("单进程渲染：%d 个产品" % len(selected))
        render_serial()

    for product_id in selected:
        spec = PRODUCTS[product_id]
        domain_name = spec.get("domain", DEFAULT_DOMAIN)
        subdir = out_dir / spec["subdir"]
        frames = []
        for lead in LEADS:
            valid = run_dt + timedelta(hours=lead)
            stamp = valid.strftime("%Y%m%d%H")
            frames.append(
                {
                    "s": stamp,
                    "valid_utc": valid.strftime("%Y-%m-%d %H:%M UTC"),
                    "lead": lead,
                    "file": spec["prefix"] + stamp + ".png",
                }
            )
        overview_name = ""
        if not args.no_overview:
            overview = make_overview(
                run_dt, spec, subdir,
                subdir / ("overview_%s.png" % run_dt.strftime("%Y%m%d%H")))
            if overview is not None:
                overview_name = overview.name
        manifest = {
            "product": product_id,
            "run": run_dt.strftime("%Y-%m-%d %H:%M UTC"),
            "run_iso": run_dt.isoformat(),
            "generated": generated,
            "source": "ECMWF IFS 0.25° via Open-Meteo",
            "overview": overview_name,
            "region": {
                "west": DOMAINS[domain_name]["west"],
                "south": DOMAINS[domain_name]["south"],
                "east": DOMAINS[domain_name]["east"],
                "north": DOMAINS[domain_name]["north"],
            },
            "frames": frames,
        }
        (subdir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        log("已更新 %s" % (subdir / "manifest.json"))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
