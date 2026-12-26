"""소형 무인 연구용 잠수정 — 1차 개념설계 계산 (민간 · 연구 · 소프트웨어 시험용)

모든 입력은 '컨셉 가정값'이다. 시제품 제작 전에 반드시 전문가 검토와 수압 시험이 필요하다.
식은 공개된 교과서 수준(Roark, Bresse 식, 액추에이터 디스크 이론)만 쓴다.
"""
import math

G = 9.81
RHO_SW = 1025.0          # 해수 밀도 kg/m3

# ---------- 요구사양 (가정) ----------
RATED_DEPTH = 100.0      # m 운용 심도
SPEED = 1.5              # m/s (약 3 knot) 순항
SF_COLLAPSE = 3.0        # 붕괴 압력 / 운용 압력 목표 안전율
KNOCKDOWN = 0.75         # 진원도 불량 등 제작 결함 감쇠(가정)

# ---------- 압력선체: 알루미늄 6061-T6 원통 (가정) ----------
E, NU, SIGMA_Y, RHO_AL = 68.9e9, 0.33, 240e6, 2700.0
OD, WALL, LENGTH = 0.200, 0.006, 0.900
CAP_T = 0.015            # 평판 단면 두께 m (가정)

def hull():
    p_op = RHO_SW * G * RATED_DEPTH
    r_mean = OD / 2 - WALL / 2
    d_mean = 2 * r_mean
    p_yield = SIGMA_Y * WALL / r_mean                                   # 막응력 항복
    p_buckle = 2 * E / (1 - NU**2) * (WALL / d_mean) ** 3              # Bresse 탄성좌굴(긴 원통, 보수적)
    p_collapse = KNOCKDOWN * min(p_yield, p_buckle)
    # 평판 단면(단순지지 Roark): sigma = 1.24 p r^2 / t^2
    r_cap = OD / 2
    cap_stress = 1.24 * p_op * SF_COLLAPSE * r_cap**2 / CAP_T**2
    cap_t_need = r_cap * math.sqrt(1.24 * p_op * SF_COLLAPSE / SIGMA_Y)
    return dict(p_op=p_op, p_yield=p_yield, p_buckle=p_buckle, p_collapse=p_collapse,
                sf_actual=p_collapse / p_op, cap_t_need=cap_t_need,
                cap_ok=cap_stress <= SIGMA_Y, cap_stress=cap_stress)

# ---------- 부력 · 중량 ----------
def mass_budget():
    a_wall = math.pi / 4 * (OD**2 - (OD - 2 * WALL) ** 2)
    tube = a_wall * LENGTH * RHO_AL
    caps = 2 * math.pi * (OD / 2) ** 2 * CAP_T * RHO_AL + 1.5   # 단면 2개 + 플랜지·실링(가정 1.5kg)
    items = {
        "압력선체 원통": tube,
        "단면 캡·플랜지": caps,
        "배터리 0.8kWh(160Wh/kg)": 0.8 / 0.160,
        "전자장비(컴퓨터·IMU·카메라 등)": 2.0,
        "스러스터 4개": 4 * 0.4,
        "프레임·페어링": 3.0,
    }
    dry = sum(items.values())
    v_hull = math.pi / 4 * OD**2 * LENGTH
    buoy = v_hull * RHO_SW
    return items, dry, v_hull, buoy

# ---------- 추진 ----------
def propulsion():
    a_front = math.pi / 4 * OD**2
    cd, appendage = 0.30, 1.3                      # 프런탈 면적 기준 (가정)
    drag = 0.5 * RHO_SW * cd * appendage * a_front * SPEED**2
    n_thr, t_deduct = 2, 0.10                      # 주추진 2개, 추력감소계수
    thrust_each = drag / (1 - t_deduct) / n_thr
    d_prop = 0.090
    a_disk = math.pi / 4 * d_prop**2
    va = SPEED * 0.9                                # 반류 유입속도 가정
    ct = thrust_each / (0.5 * RHO_SW * a_disk * va**2)
    eta_ideal = 2 / (1 + math.sqrt(1 + ct))
    eta_prop = 0.65 * eta_ideal                    # 점성·덕트·실제 날개 손실 감쇠(가정)
    eta_motor = 0.70                               # 모터+변속 효율(가정)
    p_hydro = drag * SPEED
    p_elec = p_hydro / (eta_prop * eta_motor)
    p_hotel = 30.0                                 # 전자장비 상시 전력 W(가정)
    hours = 800.0 / (p_elec + p_hotel)             # 배터리 0.8 kWh, 가용 80%는 아래서
    return dict(drag=drag, thrust_each=thrust_each, ct=ct, eta_ideal=eta_ideal,
                eta_prop=eta_prop, p_hydro=p_hydro, p_elec=p_elec, p_hotel=p_hotel,
                hours=hours, hours_usable=hours * 0.8, d_prop=d_prop)

# ---------- 안정성 ----------
def stability(weight_kg, bg=0.03):
    w = weight_kg * G
    return dict(bg=bg, righting_10deg=w * bg * math.sin(math.radians(10)),
                righting_30deg=w * bg * math.sin(math.radians(30)))

if __name__ == "__main__":
    h = hull()
    print("== 압력선체 (6061-T6, OD %.0f mm, 벽 %.0f mm) ==" % (OD * 1e3, WALL * 1e3))
    print(f"운용 압력 {h['p_op']/1e6:.2f} MPa ({RATED_DEPTH:.0f} m)")
    print(f"항복 압력 {h['p_yield']/1e6:.2f} MPa · 탄성좌굴 {h['p_buckle']/1e6:.2f} MPa")
    print(f"붕괴 압력(감쇠 {KNOCKDOWN}) {h['p_collapse']/1e6:.2f} MPa → 안전율 {h['sf_actual']:.1f} (목표 {SF_COLLAPSE})")
    print(f"단면 필요 두께 ≥ {h['cap_t_need']*1e3:.1f} mm, 가정 {CAP_T*1e3:.0f} mm → {'OK' if h['cap_ok'] else '부족'}")
    items, dry, v, buoy = mass_budget()
    print("\n== 중량·부력 ==")
    for k, m in items.items():
        print(f"  {k:<28}{m:6.2f} kg")
    print(f"  건조 합계{'':<20}{dry:6.2f} kg")
    print(f"  선체 배수량(부력){'':<11}{buoy:6.2f} kg  (체적 {v*1e3:.1f} L)")
    ballast = buoy - dry - 0.5
    print(f"  목표 순부력 +0.5 kg → 낮은 위치 밸러스트 {ballast:.2f} kg 필요")
    p = propulsion()
    print("\n== 추진 (순항 %.1f m/s) ==" % SPEED)
    print(f"항력 {p['drag']:.1f} N · 추진기 1개당 추력 {p['thrust_each']:.1f} N (직경 {p['d_prop']*1e3:.0f} mm)")
    print(f"추력계수 CT {p['ct']:.2f} · 이상효율 {p['eta_ideal']:.2f} · 실효 프로펠러효율 {p['eta_prop']:.2f}")
    print(f"유체동력 {p['p_hydro']:.1f} W → 전기 {p['p_elec']:.0f} W + 전자장비 {p['p_hotel']:.0f} W")
    print(f"0.8 kWh 배터리: 이론 {p['hours']:.1f} h · 가용 80% {p['hours_usable']:.1f} h")
    s = stability(buoy)
    print("\n== 안정성 (BG=%.0f mm) ==" % (s['bg'] * 1e3))
    print(f"복원 모멘트 10° {s['righting_10deg']:.1f} N·m · 30° {s['righting_30deg']:.1f} N·m")
