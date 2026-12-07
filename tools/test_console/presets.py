"""100% synthetic aviation preflight meeting presets and QA test presets."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .parsers import format_segments_as_text


def _make_segments(
    entries: list[tuple[str | None, str, int]],
    *,
    start_seq: int = 1,
    start_ms: int = 0,
    gap_ms: int = 600,
) -> list[dict[str, Any]]:
    """Build sequential SOP 0.8 TranscriptSegment dicts with realistic synthetic audio timings."""
    segments: list[dict[str, Any]] = []
    cursor = start_ms
    seq = start_seq
    for speaker_id, text, duration_ms in entries:
        end_ms = cursor + duration_ms
        segments.append(
            {
                'segment_id': f'seg-{seq:04d}',
                'seq': seq,
                'text': text,
                'speaker_id': speaker_id,
                'audio_start_ms': cursor,
                'audio_end_ms': end_ms,
            }
        )
        cursor = end_ms + gap_ms
        seq += 1
    return segments


def _build_sop_presets() -> list[dict[str, Any]]:
    # Preset 1: Main meeting with intentional omissions (rules 06, 12, 13) + Supplement covering them.
    p1_main_entries: list[tuple[str | None, str, int]] = [
        ('Speaker0', '各位组员早上好，今天由我们共同执行CZ3101广州至北京大兴航班，现在开始航前协作会。', 5200),
        ('Speaker0', '先检查职业形象和飞行装具，大家制服穿戴整齐、妆容发式符合标准，指针式手表时间已校准，航班全程要保持规范形象。', 6800),
        ('Speaker1', '收到，一号位仪容仪表和飞行手表都已确认无误。', 3200),
        ('Speaker0', '下面确认签到和酒测情况，请大家逐一汇报是否完成预先准备和酒精检测。', 4800),
        ('Speaker2', '二号位已完成预先准备和出勤签到，酒测结果为零，没有异常。', 4100),
        ('Speaker0', '好的，全员签到与酒测均正常；如遇未完成或检测异常必须立即停飞补测、做好记录并向值班经理报告。', 6200),
        ('Speaker0', '接下来互相交叉检查证照、手册、登机牌和飞行物品，请打开电子证照和手机端最新版客舱乘务员手册。', 6100),
        ('Speaker3', '三号位已核对电子证照在有效期内，手册能正常打开，登机牌、工作牌、备用眼镜和手电筒都已带齐，移动终端电量百分之九十五。', 7400),
        ('Speaker0', '个人预先准备和资料箱一并确认，本次航班资料箱由二号位负责保管与清点。', 5100),
        ('Speaker2', '明白，二号位已逐项清点资料箱内单据、记录本和客舱计数器，功能均正常齐全。', 5400),
        ('Speaker0', '大家今天身心状态怎么样，有没有熬夜不适、感冒或情绪波动影响执勤的？', 4900),
        ('Speaker1', '全员休息充足，身心状态良好，可以安全执行本次航班。', 3600),
        ('Speaker0', '记住如果航前或航中感觉身体不适无法胜任岗位，一定要第一时间向我报备，必要时联系签派和值班经理调配。', 6500),
        ('Speaker0', '下面通报航班信息并结合人、机、环、管四个维度识别重点风险。', 4500),
        ('Speaker0', '人的因素方面，本班旅客一百七十二人，含两名轮椅旅客和一名无陪儿童，四号位为近期转机型组员，需要加强带教配合。', 7600),
        ('Speaker0', '航空器方面，今天执飞机型是A321neo，客舱电子记录本显示右中阅读灯有一项保留故障，已核实不影响应急撤离。', 6900),
        ('Speaker0', '环境和管理方面，广州本场午间有雷雨预警且停靠远机位摆渡登机，同时执行快速过站保障，因此本班重点风险锁定在舱门防误操作、颠簸防护和锂电池管控。', 8400),
        ('Speaker0', '现在进行号位职责和应急处置抽查，请三号位回答一下你负责的应急撤离区域划分以及陆地撤离必带物品。', 6300),
        ('Speaker3', '三号位负责中后舱右侧区域及翼上出口引导，撤离时需携带应急手电筒、扩音器并协助核对急救箱。', 6400),
        ('Speaker0', '回答准确。再抽查四号位，客舱海伦灭火瓶的航前检查标准是什么，发生初期火情怎么规范使用？', 6200),
        ('Speaker4', '检查压力表指针在绿色区域、铅封完好、在有效期内；使用时拔掉保险销，站在上风口对准火源根部点射扫射。', 6900),
        ('Speaker0', '很好，大家对设备位置和口令都很熟悉。接下来进入安全必讲，先讲舱门风险防控。', 5100),
        ('Speaker0', '本次A321neo舱门责任按号位分工执行，开关门与滑梯预位解除必须严格落实双人制确认、对照操作卡逐项复核并排除外界干扰，如需二次开门先确认滑梯已解除再操作。', 8800),
        ('Speaker0', '再说颠簸风险防控，航路预报巡航中段有中度颠簸，客座率较高，决定起飞后加快简餐派发并预留收餐缓冲时间，遇颠簸立即暂停热饮服务、检查安全带、管控洗手间并就近就座。', 9100),
        ('Speaker0', '最后强调锂电池风险管控，如发现充电宝冒烟或起火立即启动三人灭火小组动态分工，向飞行机组报告并准备大量不可燃液体持续降温，登机后提醒旅客严禁将锂电池放入头顶行李架且勿使用机上电源给充电宝充电。', 9800),
    ]
    p1_main = _make_segments(p1_main_entries, start_seq=1, start_ms=0)
    p1_sup_start = p1_main[-1]['audio_end_ms'] + 30_000
    p1_sup_entries: list[tuple[str | None, str, int]] = [
        ('Speaker0', '刚才主会遗漏了三项内容，现在集中补录确认一下。', 3600),
        ('Speaker0', '首先进行党员亮身份，今天机组里我和二号位是中共党员，请亮明党员身份，在急难险重任务中发挥模范带头作用并主动接受全组监督。', 7600),
        ('Speaker2', '收到，二号位作为党员一定带头落实标准，欢迎大家随时监督。', 4100),
        ('Speaker0', '第二项补录服务地图与近期高频投诉风险：本周服务风险重点是无陪儿童交接和客舱呼叫铃响应超时，近期多起投诉集中在餐饮高峰期呼叫铃未及时应答。', 8200),
        ('Speaker0', '针对这个服务差错，我们约定发餐期间保留一名组员专门巡视回应呼叫铃，无陪儿童落座后提前做好交接单核对与专人照护。', 7200),
        ('Speaker0', '第三项补录运行目标关门时间，本次航班目标关门时间为零九点四十分，如遇远机位摆渡迟滞或特殊旅客登机影响关门，务必第一时间向我报告并加强前后舱联动配合，确保准点关门。', 9200),
    ]
    p1_sup = _make_segments(p1_sup_entries, start_seq=len(p1_main) + 1, start_ms=p1_sup_start)

    # Preset 2: Main meeting covering all 13 rules directly (skip supplement -> generate minutes).
    p2_main_entries: list[tuple[str | None, str, int]] = [
        ('Speaker0', '大家好，欢迎参加CZ3527广州至上海虹桥航班航前协作会，今天由我们五人共同保障。', 5000),
        ('Speaker0', '第一步核查职业形象与飞行装具，大家制服、名牌、丝巾和妆容都符合规范，飞行手表已同步北京时间，全程保持标准职业形象。', 6900),
        ('Speaker1', '全组形象和飞行手表已交叉核对完毕，均符合出勤要求。', 3600),
        ('Speaker0', '第二步确认预先准备、签到及酒测，请大家汇报情况。', 3900),
        ('Speaker2', '全员已完成系统预先准备和签到，酒精测试全部通过无异常。', 4200),
        ('Speaker0', '好的，若发现未签到或酒测异常必须按规定补测留档并第一时间上报值班经理。', 5200),
        ('Speaker0', '第三步核对证照、手册、登机牌和个人飞行物品，请逐一展示电子证照与客舱手册界面。', 5600),
        ('Speaker3', '电子证照全部有效，最新版手册可正常打开，登机牌、任务书、备用眼镜、手电筒齐全，移动终端电量均在百分之九十以上。', 7100),
        ('Speaker0', '第四步确认个人预先准备和资料箱责任，本班资料箱由三号位担任负责人。', 4900),
        ('Speaker3', '三号位已清点资料箱全部应急卡片、单据和客舱计数器，功能正常、件数无缺漏。', 5500),
        ('Speaker0', '第五步进行身心健康确认，请问各位今天身体和心理状态是否都适合执行航班？', 4900),
        ('Speaker4', '报告乘务长，大家精神饱满、无身体不适，可以正常执勤。', 3900),
        ('Speaker0', '如有任何头晕、发烧或情绪紧张等无法执勤情形，务必立即报备，由我协调签派和值班经理处置。', 5900),
        ('Speaker0', '第六步党员亮身份，本次航班我和一号位是党员，请亮出党员身份，主动靠前承担重难点任务并接受组员监督。', 6600),
        ('Speaker1', '明白，一号位作为党员一定做好模范带头，接受大家监督。', 3900),
        ('Speaker0', '下面按人、机、环、管通报航班信息并识别重点风险。', 4200),
        ('Speaker0', '人的因素：全舱一百六十名旅客，客座率较高，有两名老年轮椅旅客和一名孕妇旅客；航空器因素：执飞B737-800，设备状态良好无影响安全的保留故障。', 8400),
        ('Speaker0', '环境与管理因素：上海虹桥目的地午后有阵雨和轻度颠簸预报，今天廊桥登机但属于一刻登机快速过站，重点风险确定为舱门防误操作、颠簸防护和锂电池起火应急。', 8900),
        ('Speaker0', '现在抽查号位职责与应急处置，请二号位说明后舱应急撤离区域职责和撤离必带物品。', 5800),
        ('Speaker2', '二号位负责后舱左侧出口及最后六排旅客疏散，撤离时携带应急手电筒和机载应急医疗箱，大声发出撤离口令。', 6700),
        ('Speaker0', '很好。再抽查四号位，便携式防烟面罩PBE的航前检查要点和佩戴操作步骤是什么？', 5600),
        ('Speaker4', '检查包装真空密封完好、湿度指示器为蓝色且在有效期内；使用时撕开包装套入头部拉紧颈封，触发供氧并注意远离明火。', 7400),
        ('Speaker0', '回答准确清晰，岗位掌握扎实。下面进入安全必讲第一项：舱门风险防控。', 5100),
        ('Speaker0', '各号位核对B737-800舱门操作卡与检查责任，警惕快速过站和外部敲门干扰引发的滑梯误放差错，严格落实双人制交叉检查与二次开门先确认滑梯状态。', 8500),
        ('Speaker0', '安全必讲第二项：颠簸风险防控。结合巡航中段EDR颠簸预报与高客座率，决定将热饮改为温水并压缩发餐时长；遇颠簸立即广播系紧安全带、巡舱锁闭洗手间、关注孕妇旅客并就近就座。', 9200),
        ('Speaker0', '安全必讲第三项：锂电池风险管控。若发生手机或充电宝热失控冒烟，立即按三人灭火小组动态分工处置，报告驾驶舱并准备消防水持续浇灌降温，同时登机时严查行李架充电宝存放和座椅夹缝手机掉落。', 9800),
        ('Speaker0', '服务必讲：本周服务地图高频投诉风险为航延合规沟通与特殊旅客登机衔接，近期投诉反映广播频次不足导致旅客焦虑。', 7400),
        ('Speaker0', '我们提前做好服务预案，如出现流控等待每二十分钟同步进展，安排一号位和四号位定点对接轮椅及孕妇旅客，避免服务差错。', 7100),
        ('Speaker0', '最后是运行必讲：系统显示本班目标关门时间为十一点二十分，发现旅客未到、行李超限或特情处置可能影响关门时必须第一时间报告我，前后舱与地服加强联动确保准点关门。', 9100),
        ('Speaker1', '全组清楚明白，各项安全和运行措施都会严格落实到位。', 3800),
    ]
    p2_main = _make_segments(p2_main_entries, start_seq=1, start_ms=0)

    # Preset 3: Multi-turn Q -> A -> Q spot-check dialogue + detailed safety risk case discussion.
    p3_main_entries: list[tuple[str | None, str, int]] = [
        ('Speaker0', '各位组员下午好，现在召开CZ6209深圳至成都天府航前协作会。', 4500),
        ('Speaker0', '先完成协作确认：全组仪容仪表规范、飞行手表正常、预先准备和酒测均已完成且无异常，如有酒测异常必须立即停飞补测上报。', 7200),
        ('Speaker1', '电子证照、最新版手册、登机牌、手电筒和移动终端电量已逐一交叉确认正常，资料箱由我负责并已清点齐全。', 6700),
        ('Speaker0', '大家今天身心健康状态都良好吧？如果身体不适或疲劳无法执勤一定要立刻报备联系值班经理。', 5600),
        ('Speaker2', '全员身心状态良好，可以安全执行航班；今天我和乘务长两名党员已亮明身份，带头履职并接受大家监督。', 6100),
        ('Speaker0', '航班信息方面，本班执飞A320neo，旅客一百五十八人，含三名无陪儿童和一名盲人旅客；成都天府傍晚有低云和进近轻至中度颠簸预警，且为快速过站，重点风险是应急处置、舱门防误开和客舱锂电池起火。', 9800),
        # Multi-turn Q -> A -> Q #1 (岗位职责与应急设备抽查)
        ('Speaker0', '下面进入号位职责与应急处置多轮抽查。二号位，如果本班发生陆地紧急撤离，你的责任区域划分和撤离必带物品是什么？', 7100),
        ('Speaker2', '报告乘务长，我负责翼上紧急出口前后十排旅客的组织指挥，撤离时需携带应急手电筒和便携式扩音器。', 6200),
        ('Speaker0', '追问一下，如果你在检查翼上出口时发现外侧机翼出现明火或燃油泄漏，你应该怎么调整指挥并喊什么口令？', 6600),
        ('Speaker2', '立即判为不可用出口，用身体挡住出口防止旅客开启，大声喊“此处危险，转向前后出口撤离”，并引导旅客分流至可用舱门。', 7400),
        ('Speaker0', '非常准确。接着追问三号位，客舱便携式氧气瓶的航前检查标准包括哪几项？', 5400),
        ('Speaker3', '需要检查固定完好、压力表指针在规定绿区压力以上、配齐氧气面罩、外包装清洁且在有效检定周期内。', 6300),
        ('Speaker0', '再追问一句，为旅客供氧时对流量调节和周围环境有什么硬性安全限制？', 5200),
        ('Speaker3', '低流量每分钟两升、高流量每分钟四升，使用前清除旅客面部油脂并严格确保周边无明火和易燃物，压力降至最低红线前及时更换备用瓶。', 7600),
        ('Speaker0', '回答非常扎实，四号位刚才对灭火瓶的检查压力范围略微犹豫，会后由一号位带着对照检查单现场复核一遍。', 6500),
        # Detailed Risk Case #1 (舱门风险防控案例)
        ('Speaker0', '下面结合一则近期典型风险案例讲解舱门风险防控。', 4100),
        ('Speaker0', '事件背景是某航班在快速过站完成客梯车撤离后，地面人员临时敲门要求递交补办舱单，一名乘务员受到外界催促干扰，未执行双人复核且未确认滑梯手柄状态，险些在预位状态下二次开启舱门。', 9600),
        ('Speaker0', '针对这类风险，我们的处置和TEM防控措施是：严格落实A320neo舱门操作卡与双人制口令复核，任何外界敲门干扰先停顿三秒确认滑梯解除，二次开门前必须由交叉检查人复核观察窗和预位杆后再操作。', 9800),
        ('Speaker1', '明白，前舱一左和一右门我们一定严格执行双人互查和停顿确认，绝不抢秒操作。', 4900),
        # Detailed Risk Case #2 (锂电池风险案例)
        ('Speaker0', '接下来再剖析一起锂电池热失控案例，强化锂电池风险管控。', 4600),
        ('Speaker0', '此前某航班巡航阶段，一名旅客座椅下的充电宝因挤压发生冒烟异味并伴有局部高温，如果处置不及时极易引燃座椅海绵引发客舱明火。', 7900),
        ('Speaker0', '一旦遇到此类情况，我们必须立即启动三人灭火小组动态分工：第一发现人迅速使用海伦灭火瓶控火，第二人穿戴PBE准备大量饮用水持续浇灌冷却并通知驾驶舱，第三人疏散周边旅客并做好后续隔离监控；登机后也要提醒旅客充电宝随身放置、手机滑入座椅缝隙切勿自行调节电动座椅。', 11200),
        ('Speaker3', '收到，登机迎客和巡舱时我们会重点提醒锂电池合规放置并盯防座椅夹缝掉落。', 5100),
        # Remaining rules: 颠簸、服务、关门时间
        ('Speaker0', '再布置颠簸风险防控：结合成都进近中度颠簸预报，今天缩短餐食回收节奏，提前十五分钟完成客舱安全检查，遇颠簸果断停止热饮服务、逐排核对安全带和洗手间并安排组员就近就座。', 9100),
        ('Speaker0', '服务地图与近期高频投诉风险方面，本周重点关注盲人旅客全程引导与无陪儿童信息衔接，近期有投诉指出特殊旅客落座后未做客舱设施定位介绍。', 8100),
        ('Speaker0', '今天由一号位专门协助盲人旅客熟悉呼叫铃、洗手间方位和安全出口位置，二号位做好三名无陪儿童的专人陪护和交接单双签。', 7400),
        ('Speaker0', '最后明确目标关门时间为十六点零五分，任何涉及特殊旅客登机、行李超件或地面保障延迟可能影响关门的情况，必须第一时间向我报告并加强联动配合。', 8400),
        ('Speaker2', '清楚明白，全组按分工立即登机准备。', 3200),
    ]
    p3_main = _make_segments(p3_main_entries, start_seq=1, start_ms=0)

    presets = [
        {
            'id': 'preset-main-and-supplement',
            'name': '主会含遗漏 + 补录完整流程',
            'description': '25 段主会转写（故意遗漏党员亮身份、服务地图高频投诉、目标关门时间 3 条规则）+ 6 段补录转写，验证主会末检识别遗漏、补录回补与最终协作纪要。',
            'mode': 'main_and_supplement',
            'meeting_info': {
                'flight_no': 'CZ3101',
                'flight_date': '2026-12-03',
                'departure': 'CAN',
                'arrival': 'PEK',
                'aircraft_type': 'A321neo',
                'crew_leader_name': '林嘉明',
                'crew_leader_employee_no': 'EMP80102',
                'department': '客舱一部',
            },
            'main_segments': p1_main,
            'supplement_segments': p1_sup,
        },
        {
            'id': 'preset-main-direct-minutes',
            'name': '主会全覆盖直出协作纪要',
            'description': '30 段主会转写完整覆盖全部 13 条静态 SOP 规则，适用于主会末检后直接跳过补录、一键生成协作会议纪要。',
            'mode': 'main_only',
            'meeting_info': {
                'flight_no': 'CZ3527',
                'flight_date': '2026-12-03',
                'departure': 'CAN',
                'arrival': 'SHA',
                'aircraft_type': 'B737-800',
                'crew_leader_name': '周安琪',
                'crew_leader_employee_no': 'EMP80215',
                'department': '客舱二部',
            },
            'main_segments': p2_main,
            'supplement_segments': [],
        },
        {
            'id': 'preset-qa-and-case',
            'name': '多轮 Q→A→Q 抽查与风险案例讨论',
            'description': '28 段主会转写，重点包含两轮连续 Q→A→Q 岗位/设备抽查问答及舱门、锂电池风险案例背景与防控处置，验证纪要 qa 气泡与 case 卡片渲染。',
            'mode': 'qa_and_case',
            'meeting_info': {
                'flight_no': 'CZ6209',
                'flight_date': '2026-12-03',
                'departure': 'SZX',
                'arrival': 'CTU',
                'aircraft_type': 'A320neo',
                'crew_leader_name': '陈思远',
                'crew_leader_employee_no': 'EMP80344',
                'department': '客舱三部',
            },
            'main_segments': p3_main,
            'supplement_segments': [],
        },
    ]

    for preset in presets:
        preset['main_transcript_text'] = format_segments_as_text(preset['main_segments'])
        preset['supplement_transcript_text'] = format_segments_as_text(preset['supplement_segments'])
    return presets


_SOP_PRESETS = _build_sop_presets()

_QA_PRESETS: dict[str, Any] = {
    'questions': [
        {
            'id': 'Q1',
            'label': 'Q1 · DOCX 多条款（证件用具与箱包托运）',
            'tag': 'supported',
            'question': '客舱乘务员执勤期间必须随身携带哪些证件和用具？飞行箱包托运有哪些具体规定？',
        },
        {
            'id': 'Q2',
            'label': 'Q2 · PDF 第 3 章（舱门防控与手册优先级）',
            'tag': 'supported',
            'question': '客舱机组操作手册中，舱门风险防控有哪些核心策略和具体措施？当机型手册或客舱乘务员手册要求出现冲突时应按什么优先级执行？',
        },
        {
            'id': 'Q3',
            'label': 'Q3 · 部分覆盖护栏（6 类核心风险 + 手册外餐补）',
            'tag': 'partially_supported',
            'question': '客舱安全管理重点关注的六类核心风险是什么？另外，国际航线客舱机组驻外期间的每日餐补美元标准是多少？',
        },
    ],
    'faqs': [
        {
            'faq_id': 'faq-synth-01',
            'question': '航前酒测未通过或设备异常时应如何处置？',
            'answer': '遇酒精检测未通过或设备读数异常时，须立即停止当班执勤，按规定进行复测留档，并第一时间向乘务长及值班经理报告。',
            'category': '航前准备',
            'keywords': ['酒测', '异常处置', '复测', '报告'],
        },
        {
            'faq_id': 'faq-synth-02',
            'question': '客舱二次开启舱门前必须完成哪些确认动作？',
            'answer': '二次开启舱门前必须排除外界干扰，先确认滑梯处于解除预位状态并经双人交叉复核观察窗与预位杆后，方可按操作卡开舱门。',
            'category': '舱门安全',
            'keywords': ['二次开门', '双人制', '滑梯预位', '舱门操作'],
        },
        {
            'faq_id': 'faq-synth-03',
            'question': '巡航中遭遇中度以上颠簸时客舱服务应如何调整？',
            'answer': '遭遇中度以上颠簸时须立即暂停热饮与餐车服务，收好餐车并固定设备，广播并逐排检查旅客安全带、锁闭洗手间，乘务员就近就座系好安全带。',
            'category': '颠簸防护',
            'keywords': ['颠簸', '热饮', '安全带', '洗手间管控'],
        },
    ],
}


def get_sop_presets() -> list[dict[str, Any]]:
    return deepcopy(_SOP_PRESETS)


def get_qa_presets() -> dict[str, Any]:
    return deepcopy(_QA_PRESETS)


_RISK_PRESETS: list[dict[str, Any]] = [
    {
        'id': 'risk-preset-door-coop',
        'name': '双人舱门操作协作',
        'logic_label': 'AND',
        'tags': ['AND 组合', '嵌套对象/数组', '含手册条款'],
        'description': 'AT3/L4（放单95天）+ AT4/R4（放单70天）双侧主舱门新放单协作，含 ai_prompt 与《客舱乘务员手册》章节条款。',
        'payload': {
            'request_id': 'risk-syn-door-01',
            'flight': {
                'flight_no': 'SYN3102',
                'flight_date': '2026-12-07',
                'flight_id': 'FLT-SYN3102-01',
                'departure': '广州白云',
                'arrival': '北京大兴',
                'aircraft_type': 'A330-300',
                'data_as_of': '2026-12-07T04:00:00Z',
            },
            'rule': {
                'rule_id': 'rule-door-coop-new-crew',
                'rule_name': '双人舱门操作协作风险',
                'combination_logic': 'AND',
                'ai_prompt': '写明本班命中的新放单乘务员号位、对应舱门及放单天数，说明后舱门区双人操作与防滑梯误放风险，并给出登机及关门前的协作宣讲要点。',
                'knowledge_content': (
                    '依据《客舱乘务员手册》2.3.3 机组协同准备会、3.3.1.5 舱门正常打开与关闭（10）-（12）及 '
                    '3.3.2.1 滑梯预位与解除双人复核规定：放单不足100天的乘务员担任主舱门号位时，开关舱门与滑梯预位/'
                    '解除须严格对照操作卡执行口令复核与双人交叉检查，排除外界催促干扰，严禁抢秒操作。'
                ),
            },
            'factors': [
                {
                    'factor_code': 'crew_new_release_door',
                    'factor_name': '新放单乘务员担任主舱门号位',
                    'matched_conditions': ['主舱门号位存在放单天数 < 100 天组员（2人）'],
                    'source_data': {
                        '门区': '后舱4号门区（L4/R4）',
                        '涉及人数': 2,
                        '组员明细': [
                            {
                                '号位': 'AT3',
                                '负责舱门': 'L4',
                                '乘务员代号': 'SYN-CREW-03',
                                '机型放单天数': 95,
                                '资历标记': '新放单',
                            },
                            {
                                '号位': 'AT4',
                                '负责舱门': 'R4',
                                '乘务员代号': 'SYN-CREW-04',
                                '机型放单天数': 70,
                                '资历标记': '新放单',
                            },
                        ],
                    },
                },
                {
                    'factor_code': 'door_cross_check_pairing',
                    'factor_name': '同门区双侧均为新放单搭档',
                    'matched_conditions': ['L4 与 R4 交叉检查搭档放单天数均 < 100 天'],
                    'source_data': {
                        '配对舱门': ['L4', 'R4'],
                        '交叉检查搭档': {'左侧号位': 'AT3', '右侧号位': 'AT4'},
                        '带教要求': '关门预位及落地解除前须由乘务长或资深号位重点督导复核',
                    },
                },
            ],
        },
    },
    {
        'id': 'risk-preset-special-pax',
        'name': '特殊旅客组合保障',
        'logic_label': 'SINGLE',
        'tags': ['单因子', '数组型源数据', '无手册依据'],
        'description': '轮椅旅客 51A + 无人陪伴儿童 61C + 58A-58C 担架与特殊餐食，knowledge_content 为 null，验证不编造条款且精准锚定座位号。',
        'payload': {
            'request_id': 'risk-syn-pax-02',
            'flight': {
                'flight_no': 'SYN5208',
                'flight_date': '2026-12-07',
                'flight_id': 'FLT-SYN5208-01',
                'departure': '深圳宝安',
                'arrival': '上海虹桥',
                'aircraft_type': 'A321neo',
                'data_as_of': '2026-12-07T04:15:00Z',
            },
            'rule': {
                'rule_id': 'rule-special-pax-combo',
                'rule_name': '特殊旅客组合保障提示',
                'ai_prompt': '按本班确认记录写明各类特殊旅客座位号、类别与交接/餐食保障要求，明确对应舱区号位分工与应急协助提醒，无手册内容时不得编造条款号。',
                'knowledge_content': None,
            },
            'factors': [
                {
                    'factor_code': 'special_pax_bundle',
                    'factor_name': '特殊旅客多类别叠加',
                    'matched_conditions': [
                        '存在轮椅旅客（51A）',
                        '存在无人陪伴儿童（61C）',
                        '存在担架旅客及特殊餐食保障',
                    ],
                    'source_data': [
                        {
                            '座位号': '51A',
                            '类别': '轮椅旅客（WCHC）',
                            '保障要求': '登离机需客舱窄型轮椅与地服协助，起飞前向对应号位明确撤离协助分工',
                        },
                        {
                            '座位号': '61C',
                            '类别': '无人陪伴儿童（UM）',
                            '年龄': 8,
                            '保障要求': '登机核验交接文件袋，落地后由地服陪同并与接机人核对证件完成交接',
                        },
                        {
                            '座位号': '58A-58C',
                            '类别': '担架旅客（STCR）与低糖特殊餐食（DBML）',
                            '陪同人数': 1,
                            '保障要求': '后舱担架已安装固定，发餐前复核 58A 专属 DBML 餐食标签并确认备用氧气瓶位置',
                        },
                    ],
                }
            ],
        },
    },
    {
        'id': 'risk-preset-weather-diversion',
        'name': '航路复杂天气与备降风险',
        'logic_label': 'OR',
        'tags': ['OR 组合', '多段手册依据', '气象与颠簸'],
        'description': '目的地雷雨强侧风（侧风 28 kt / 能见度 1200 m）或航路中重度颠簸预警，附多段落客舱颠簸及备降处置程序。',
        'payload': {
            'request_id': 'risk-syn-wx-03',
            'flight': {
                'flight_no': 'SYN6805',
                'flight_date': '2026-12-07',
                'flight_id': 'FLT-SYN6805-01',
                'departure': '广州白云',
                'arrival': '成都天府',
                'aircraft_type': 'B737-800',
                'data_as_of': '2026-12-07T04:30:00Z',
            },
            'rule': {
                'rule_id': 'rule-enroute-weather-diversion',
                'rule_name': '航路复杂天气与备降风险',
                'combination_logic': 'OR',
                'ai_prompt': '写明本班命中的目的地雷雨强侧风数值、能见度及航路中重度颠簸预警信息，结合手册颠簸处置与备降程序提出供餐调整、客舱防伤和备降沟通宣讲要点。',
                'knowledge_content': (
                    '《客舱乘务员手册》4.2.3 颠簸等级识别与航前服务调整：航路预报存在中度及以上颠簸时，乘务长须在航前协作会'
                    '与飞行机组核实预计颠簸时段与高度层，提前优化餐饮派发节奏，必要时将热饮改为常温饮品并预留提前收餐缓冲时间。\n\n'
                    '《客舱乘务员手册》4.2.4 颠簸发生时客舱防护程序：当安全带信号灯亮起或接到驾驶舱颠簸指令时，须立即停止客舱'
                    '服务、固定餐车与厨房门锁，广播提醒并逐排检查旅客及婴儿安全带系紧情况，管控并锁闭洗手间，全体乘务员就近就座系好安全带。\n\n'
                    '《客舱乘务员手册》5.4.2 复杂天气备降与复飞客舱协同：当目的地受雷雨、强侧风或低能见度影响可能出现盘旋等待或'
                    '备降时，乘务组应提前完成落地前安全复核，清点机上饮用水与应急餐食余量，并与驾驶舱约定复飞或备降时的客舱广播沟通口令。'
                ),
            },
            'factors': [
                {
                    'factor_code': 'dest_thunderstorm_crosswind',
                    'factor_name': '目的地雷雨与强侧风预警',
                    'matched_conditions': [
                        '目的地侧风 28 kt >= 25 kt',
                        '目的地能见度 1200 m <= 1600 m',
                    ],
                    'source_data': {
                        '机场': '成都天府',
                        '天气现象': '雷雨伴强阵风',
                        '侧风_kt': 28,
                        '能见度_m': 1200,
                        '预计影响时段': '14:30-16:30（北京时间）',
                        '备降风险提示': '落地窗口受限，存在盘旋等待或备降重庆江北可能',
                    },
                },
                {
                    'factor_code': 'enroute_severe_turbulence',
                    'factor_name': '航路中重度颠簸预警',
                    'matched_conditions': ['巡航中段预报中重度颠簸（EDR 0.48）'],
                    'source_data': {
                        '颠簸等级': '中重度颠簸',
                        '预计高度层': 'FL310-FL350',
                        '预计时段': '起飞后55分钟至落地前35分钟',
                        'EDR峰值': 0.48,
                    },
                },
            ],
        },
    },
    {
        'id': 'risk-preset-cabin-mel',
        'name': '客舱设施保留故障 MEL',
        'logic_label': 'AND',
        'tags': ['AND 组合', '省略 factor_code', '设备/座位事实'],
        'description': '前厨房 2 号烤箱故障 + 32B 座椅靠背锁定保留故障（SIM-DEF-01），全部因子省略 factor_code 验证通用兼容性。',
        'payload': {
            'request_id': 'risk-syn-mel-04',
            'flight': {
                'flight_no': 'SYN7412',
                'flight_date': '2026-12-07',
                'flight_id': 'FLT-SYN7412-01',
                'departure': '上海浦东',
                'arrival': '西安咸阳',
                'aircraft_type': 'A320neo',
                'data_as_of': '2026-12-07T04:45:00Z',
            },
            'rule': {
                'rule_id': 'rule-cabin-mel-defects',
                'rule_name': '客舱设施保留故障（MEL）联合影响',
                'combination_logic': 'AND',
                'ai_prompt': '说明本班前厨房设备与客舱座椅的已确认保留故障位置、编号及限制措施，提醒乘务组做好餐食加热调整、停用标识核对以及受影响座位旅客沟通。',
                'knowledge_content': (
                    '参考《客舱乘务员手册》6.8.3.2 厨房电器保留故障隔离与 6.8.5.1 座椅靠背锁定处置：'
                    '停用烤箱须核对跳开关断开及停用标识完好，严禁通电或存放可燃物；靠背锁定座椅须在登机后主动向对应座位旅客说明并评估调座安排。'
                ),
            },
            'factors': [
                {
                    'factor_name': '前厨房加热设备保留故障',
                    'matched_conditions': ['前厨房存在未排除 MEL 保留故障（1项）'],
                    'source_data': {
                        '故障编码': 'SIM-MEL-OVEN-02',
                        '区域': '前厨房',
                        '设备名称': '2号烤箱',
                        '故障状态': 'MEL保留停用',
                        '使用限制': '已拔出跳开关并粘贴停用标签，本班热餐需改由后厨房烤箱分批加热',
                    },
                },
                {
                    'factor_name': '客舱座椅靠背保留故障',
                    'matched_conditions': ['客舱座椅存在保留故障记录（SIM-DEF-01）'],
                    'source_data': [
                        {
                            '故障编码': 'SIM-DEF-01',
                            '座位号': '32B',
                            '故障类型': '座椅靠背锁定',
                            '故障描述': '32B 座椅靠背机械锁定在直立位无法调节后仰',
                            '故障状态': '故障未排除（MEL保留）',
                            '处理措施': '不影响起降安全，登机前核查 32B 旅客入座情况并做好沟通或空位调换预案',
                        }
                    ],
                },
            ],
        },
    },
]


def get_risk_presets() -> list[dict[str, Any]]:
    return deepcopy(_RISK_PRESETS)
