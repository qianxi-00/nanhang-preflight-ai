"""Lexical-only Recall@10 evaluation gate for Q8 & Q14 using tests/fixtures/qa_recall_eval.jsonl."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

from preflight_ai.modules.qa import knowledge as qa_knowledge
from preflight_ai.modules.qa.knowledge import Knowledge, _terms, contextual_text, query_terms_with_weights
from preflight_ai.platform.qa_index_store import IndexStore


FIXTURE_PATH = Path(__file__).resolve().parent / 'fixtures' / 'qa_recall_eval.jsonl'

# Synthetic multi-manual civil aviation corpus (64 chunks across 4 manuals, including realistic decoys).
_CORPUS_DOCS: dict[str, tuple[str, list[dict]]] = {
    'ccom': (
        '客舱乘务员运行手册.txt',
        [
            {
                'section': '1.3 手册适用与修订',
                'clause': '1.3.2',
                'quote': '1.3.2 当机型手册与客舱乘务员手册规定出现冲突时，应遵循从严原则按更高安全标准和执行标准落实。',
            },
            {
                'section': '2.1 航前准备与协作',
                'clause': '2.1.1',
                'quote': '2.1.1 航前协作会由主任乘务长或当班乘务长主持，全体客舱组员须在起飞前90分钟完成签到并核对航班信息。',
            },
            {
                'section': '2.2 执勤资质与证照',
                'clause': '2.2.3',
                'quote': '2.2.3 客舱乘务员执勤期间必须随身携带有效的体检合格证、训练合格证及空勤登机证原件以备查验。',
            },
            {
                'section': '2.4 执勤期与休息期',
                'clause': '2.4.1',
                'quote': '2.4.1 单日执勤期原则上不得超过14小时，两次执勤期之间须安排不少于连续10小时的休息期。',
            },
            {
                'section': '3.1 危险品与便携式电源',
                'clause': '3.1.2',
                'quote': '3.1.2 旅客随身携带的移动电源额定能量不超过100Wh无需批准；超过100Wh但不超过160Wh须经航空公司批准且每人限带两块。',
            },
            {
                'section': '3.1 危险品与便携式电源',
                'clause': '3.1.3',
                'quote': '3.1.3 额定能量超过160Wh的备用锂电池严禁作为行李托运或随身携带登机，标识不清的电池同样拒绝运输。',
            },
            {
                'section': '3.3 机上消防处置',
                'clause': '3.3.1',
                'quote': '3.3.1 发现客舱明火时立即取用就近手提式灭火瓶，拉断铅封拔出保险销，距火源约2米对准火焰根部扫射。',
            },
            {
                'section': '4.1 客舱座位管理',
                'clause': '4.1.4',
                'quote': '4.1.4 应急出口座位旅客须年满15周岁、具备正常视听与行动能力并愿意在紧急情况下协助撤离。',
            },
            {
                'section': '4.3 电子设备管理',
                'clause': '4.3.1',
                'quote': '4.3.1 滑行、起飞及着陆阶段使用便携式电子设备须开启飞行模式并关闭蜂窝移动通信功能，大型设备须收妥固定。',
            },
            {
                'section': '5.1 特殊旅客保障',
                'clause': '5.1.1',
                'quote': '5.1.1 无人陪伴儿童登机前须逐项核对交接单与监护人联系方式，机上安排专人照料餐食、饮水与洗手间陪同。',
            },
            {
                'section': '5.1 特殊旅客保障',
                'clause': '5.1.2',
                'quote': '5.1.2 担架旅客登机后须逐一复核担架固定锁扣与安全带紧固状态，由区域负责乘务员与安全员双人确认签字。',
            },
            {
                'section': '5.1 特殊旅客保障',
                'clause': '5.1.3',
                'quote': '5.1.3 孕妇旅客怀孕不足32周一般按普通旅客承运；32周至36周须提供医疗证明；超过36周原则上不予承运。',
            },
            {
                'section': '5.1 特殊旅客保障',
                'clause': '5.1.4',
                'quote': '5.1.4 婴儿摇篮仅限安装于指定隔板排，最大承重11公斤，起飞着陆及遭遇颠簸时抱出婴儿并系好婴儿安全带。',
            },
            {
                'section': '5.1 特殊旅客保障',
                'clause': '5.1.5',
                'quote': '5.1.5 导盲犬进入客舱须查验工作犬证与检疫证明，安排在非应急出口靠窗或隔板座位并全程佩戴防咬嘴套及牵引绳。',
            },
            {
                'section': '6.1 延误与航后清舱',
                'clause': '6.1.2',
                'quote': '6.1.2 航班机上延误超过两小时须按客舱服务流程每30分钟广播一次最新动态并主动提供饮用水与必要餐食。',
            },
            {
                'section': '6.1 延误与航后清舱',
                'clause': '6.1.5',
                'quote': '6.1.5 航后清舱检查须按标准逐排复查行李架、座椅口袋、洗手间及救生衣袋，严防遗留物品与外来物。',
            },
            # Decoys with generic manual/aviation terms to stress title-bias & precision
            *[
                {
                    'section': f'附录 客舱常规勤务说明第{i}节',
                    'clause': f'9.1.{i}',
                    'quote': f'9.1.{i} 客舱乘务员日常服务礼仪与广播用语示例第{i}条：保持微笑服务，规范仪容仪表，落实标准问候用语。',
                }
                for i in range(1, 9)
            ],
        ],
    ),
    'door': (
        '舱门防误放与操作程序手册.txt',
        [
            {
                'section': '3.2 舱门风险防控',
                'clause': '3.2.1.4',
                'quote': '3.2.1.4 开关舱门及应急滑梯预位、解除预位必须严格执行双人制交叉核对与口述复诵，确认指示牌状态一致。',
            },
            {
                'section': '3.2 舱门风险防控',
                'clause': '3.2.2',
                'quote': '3.2.2 若发生应急滑梯误放，严禁尝试手动收回，须第一时间拉起安全警示带、切断区域通道并立即报告机长与地面。',
            },
            {
                'section': '3.2 舱门风险防控',
                'clause': '3.2.3',
                'quote': '3.2.3 操作滑梯预位杆时若发现卡滞或阻力异常无法到位，须立即停止操作，切勿强行扳动并通知机务确认排故。',
            },
            {
                'section': '3.2 舱门风险防控',
                'clause': '3.2.4',
                'quote': '3.2.4 舱门观察窗起雾结霜影响确认机外廊桥或客梯车对接时，严禁盲目开门，须通过内话联系机长并与地面人员二次确认。',
            },
            {
                'section': '3.4 驾驶舱门管控',
                'clause': '3.4.1',
                'quote': '3.4.1 正常进入驾驶舱门须先呼叫机长并经监控画面核验身份后解锁；紧急进入须输入紧急密码并等待延时倒计时开启。',
            },
            *[
                {
                    'section': f'3.9 舱门例行记录第{i}项',
                    'clause': f'3.9.{i}',
                    'quote': f'3.9.{i} 舱门例行交接登记表填写说明第{i}项：航后记录执勤组别与航段编号备查。',
                }
                for i in range(1, 6)
            ],
        ],
    ),
    'equip': (
        '客舱应急设备检查与使用指南.txt',
        [
            {
                'section': '2.1 供氧设备',
                'clause': '2.1.1',
                'quote': '2.1.1 便携式氧气瓶航前检查应确认固定牢固、面罩齐备且压力表指针不低于1500PSI，铅封完好。',
            },
            {
                'section': '2.1 供氧设备',
                'clause': '2.1.2',
                'quote': '2.1.2 便携式氧气瓶供氧过程中须持续关注表压变化，压力降至500PSI时必须立即停止供氧以防湿气进入瓶体。',
            },
            {
                'section': '2.1 供氧设备',
                'clause': '2.1.3',
                'quote': '2.1.3 旅客头顶化学氧气发生器拉动面罩触发化学反应后会持续释放高温并可能伴随焦糊气味，属正常现象切勿惊慌。',
            },
            {
                'section': '2.2 防护与救援设备',
                'clause': '2.2.1',
                'quote': '2.2.1 防烟面罩航前检查确认真空包装无漏气且湿度指示点未变色，启用后可供氧约15分钟，指示灯闪烁立即撤离。',
            },
            {
                'section': '2.2 防护与救援设备',
                'clause': '2.2.2',
                'quote': '2.2.2 旅客疑似心脏骤停时取用自动体外除颤器，按图示贴好电极片，全程严格遵循设备语音提示执行心肺复苏与除颤。',
            },
            {
                'section': '2.3 定位与医疗设备',
                'clause': '2.3.1',
                'quote': '2.3.1 应急定位发射机工作频段含406MHz卫星信号，水上迫降投入水中遇水自动激活，陆地迫降可手动拨至ON位发射求救。',
            },
            {
                'section': '2.3 定位与医疗设备',
                'clause': '2.3.2',
                'quote': '2.3.2 机上应急医疗箱仅限经核验具备有效医师执照的专业医护人员在机长批准后启封使用，事后填写医疗事件记录单。',
            },
            {
                'section': '2.3 定位与医疗设备',
                'clause': '2.3.3',
                'quote': '2.3.3 处置疑似传染病旅客须启用卫生防疫包，规范穿戴防护服、手套与口罩，污染物密封投入黄色医疗废物袋。',
            },
            {
                'section': '2.4 客舱通信与照明',
                'clause': '2.4.1',
                'quote': '2.4.1 若客舱内话机按键失灵无法接通内话系统，应改用邻近站点备用听筒或按约定敲门暗语与驾驶舱取得联系。',
            },
            {
                'section': '2.4 客舱通信与照明',
                'clause': '2.4.2',
                'quote': '2.4.2 客舱应急撤离灯与地板光带在主电源切断后由独立电池供电，可持续照明至少10分钟指引旅客辨识出口。',
            },
            *[
                {
                    'section': f'2.9 设备存放编码表第{i}项',
                    'clause': f'2.9.{i}',
                    'quote': f'2.9.{i} 设备清单编号贴纸巡检第{i}条：核对标签字迹清晰无卷边，按月度巡检台账归档。',
                }
                for i in range(1, 6)
            ],
        ],
    ),
    'safety': (
        '客舱安全管理与特情处置手册.txt',
        [
            {
                'section': '1.2 执勤健康与酒测',
                'clause': '1.2.1',
                'quote': '1.2.1 空勤人员执勤前须完成酒精测试，呼气酒精含量达到或超过0.02克每百毫升或拒绝检测者一律立即暂停执勤并上报。',
            },
            {
                'section': '3.1 颠簸与释压处置',
                'clause': '3.1.1',
                'quote': '3.1.1 遭遇严重颠簸时乘务员须立即停止客舱服务、就近入座系紧安全带，并快速固定餐车防止滑移伤人。',
            },
            {
                'section': '3.1 颠簸与释压处置',
                'clause': '3.1.2',
                'quote': '3.1.2 客舱释压座舱高度超过14000英尺氧气面罩自动脱落，乘务员须遵循先戴好自身面罩再协助旅客与儿童的顺序。',
            },
            {
                'section': '3.2 失火与烟雾特情',
                'clause': '3.2.1',
                'quote': '3.2.1 洗手间烟雾探测器报警后须先用手背测温确认洗手间门不烫手，再微开缝隙观察并备好灭火设备与防烟面罩。',
            },
            {
                'section': '3.2 失火与烟雾特情',
                'clause': '3.2.2',
                'quote': '3.2.2 发生锂电池热失控扑灭明火后，须将设备转移至装有水或不可燃液体的金属容器持续浸水降温防止复燃。',
            },
            {
                'section': '3.5 放行与保留故障',
                'clause': '3.5.1',
                'quote': '3.5.1 客舱应急灯等设备出现故障时须对照最低设备清单核实放行标准，确认机务签署保留故障单及运行限制后再执行航班。',
            },
            {
                'section': '4.4 陆地迫降撤离',
                'clause': '4.4.1',
                'quote': '4.4.1 陆地迫降须在90秒内组织全体旅客撤离，接地前统一发出防冲击姿势口令指导旅客低头弯腰抱膝护头。',
            },
            {
                'section': '4.5 水上迫降撤离',
                'clause': '4.5.2',
                'quote': '4.5.2 水上迫降救生船登船应坚持先老弱病残孕幼后青壮年原则，清点人数并迅速割断系留绳远离机体。',
            },
            {
                'section': '5.2 机上安保处置',
                'clause': '5.2.1',
                'quote': '5.2.1 旅客出现扰乱行为时按口头警告、书面警告与强制管束三级处置，使用塑料手铐等约束器械须经机长指令授权。',
            },
            {
                'section': '6.1 关键阶段安全管控',
                'clause': '6.1.1',
                'quote': '6.1.1 飞机处于10000英尺以下起飞着陆飞行关键阶段时执行驾驶舱无打扰原则，严禁传递非安全相关联络信息。',
            },
            {
                'section': '6.2 安全信息报告',
                'clause': '6.2.1',
                'quote': '6.2.1 发生不安全事件须履行强制报告义务，事发后24小时内通过安全信息系统提交完整事件经过与处置记录。',
            },
            *[
                {
                    'section': f'6.9 安全宣传月报第{i}期',
                    'clause': f'6.9.{i}',
                    'quote': f'6.9.{i} 季度安全文化宣贯简报第{i}期：总结优秀班组案例并开展月度安全意识培训交流。',
                }
                for i in range(1, 6)
            ],
        ],
    ),
}


class _EvalProvider:
    def __init__(self):
        self.files: dict[str, bytes] = {}

    def register(self, doc_id: str, file_name: str) -> dict:
        data = f'synthetic-eval-{doc_id}'.encode('utf-8')
        digest = sha256(data).hexdigest()
        url = f'https://eval.example.test/{doc_id}.txt'
        self.files[url] = data
        return {'file_name': file_name, 'file_url': url, 'sha256': digest}

    def file(self, url: str) -> bytes:
        return self.files[url]

    def document_status(self, payload: dict) -> None:
        pass


def _make_parser():
    by_name = {fname: chunks for _, (fname, chunks) in _CORPUS_DOCS.items()}

    def parse(file_name: str, _data: bytes) -> list[dict]:
        items = by_name[file_name]
        return [
            {
                'quote': item['quote'],
                'locator': {
                    'format': 'txt',
                    'start_line': idx,
                    'end_line': idx,
                    'section': item['section'],
                    'clause': item['clause'],
                },
            }
            for idx, item in enumerate(items, 1)
        ]

    return parse


def _load_eval_cases() -> list[dict]:
    cases = []
    for raw in FIXTURE_PATH.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if line:
            cases.append(json.loads(line))
    return cases


def _hits_match_case(hits: list[dict], case: dict) -> bool:
    expected_kws = case['expected_keywords']
    for hit in hits:
        quote = hit['quote']
        if all(kw.lower() in quote.lower() for kw in expected_kws):
            return True
    # Multi-part queries can span two distinct chunks across expected keywords.
    if case.get('category') == 'multi_part':
        combined = '\n'.join(h['quote'] for h in hits).lower()
        return all(kw.lower() in combined for kw in expected_kws)
    return False


def _evaluate_baseline_recall(tmp_path: Path, cases: list[dict]) -> float:
    """Measure pre-Q8/Q14 baseline: no synonyms, no CJK bigrams, filename dumped into body terms."""
    store = IndexStore(f'sqlite:///{(tmp_path / "baseline.db").as_posix()}', initialize=True)
    provider = _EvalProvider()
    try:
        parser = _make_parser()
        qa = Knowledge(store, provider=provider, parser=parser, retrieval_top_k=10, synonyms={})
        # Manually index with legacy baseline style (filename dumped into body terms, no bg:, no hdr:).
        for doc_id, (file_name, items) in _CORPUS_DOCS.items():
            body = provider.register(doc_id, file_name)
            qa.submit(doc_id, 'v1', body)
            claim = store.claim(60)
            assert claim is not None
            records = []
            for idx, item in enumerate(items, 1):
                locator = {'format': 'txt', 'start_line': idx, 'end_line': idx,
                           'section': item['section'], 'clause': item['clause']}
                legacy_text = contextual_text(item['quote'], file_name=file_name.removesuffix('.txt'),
                                              section=item['section'], clause=item['clause'])
                legacy_terms = ' '.join(dict.fromkeys(_terms(legacy_text)))
                records.append({'quote': item['quote'], 'locator': locator, 'terms': f' {legacy_terms} ', 'embedding': None})
            assert store.finish(claim, records=records, actual_format='txt') is True

        scope = store.snapshot()
        assert scope is not None
        matched = 0
        for case in cases:
            words, weights, parents = query_terms_with_weights(
                case['query'], include_synonyms=False, include_bigrams=False, include_headers=False,
            )
            # Simulate baseline without synonyms/bigrams by directly calling store.lexical.
            raw_hits = store.lexical(
                [row[:2] for row in scope],
                words,
                10,
                query_text=case['query'],
                term_weights=weights,
                fallback_parents=parents,
            )
            if _hits_match_case(raw_hits, case):
                matched += 1
        return matched / len(cases)
    finally:
        store.close()


def test_qa_lexical_recall_at_10_eval_gate(tmp_path):
    cases = _load_eval_cases()
    assert len(cases) >= 40, f'expected >=40 eval cases, got {len(cases)}'

    baseline_recall = _evaluate_baseline_recall(tmp_path, cases)

    store = IndexStore(f'sqlite:///{(tmp_path / "upgraded.db").as_posix()}', initialize=True)
    provider = _EvalProvider()
    try:
        qa = Knowledge(store, provider=provider, parser=_make_parser(), retrieval_top_k=10)
        for doc_id, (file_name, _) in _CORPUS_DOCS.items():
            qa.submit(doc_id, 'v1', provider.register(doc_id, file_name))
        while qa.once():
            pass
        scope = qa.snapshot()
        assert scope is not None and len(scope) == len(_CORPUS_DOCS)

        # 1. Warm L1 evaluation
        l1_matched = 0
        l1_missed: list[str] = []
        for case in cases:
            hits = qa.search(scope, case['query'])
            if _hits_match_case(hits, case):
                l1_matched += 1
            else:
                l1_missed.append(f"{case['id']}({case['category']}): {case['query']}")
        l1_recall = l1_matched / len(cases)

        # 2. Cold L2 postings evaluation (clear L1 cache before each query)
        l2_matched = 0
        for case in cases:
            with store._cache_lock:
                store._lex_cache.clear()
                store._lex_cache_chunks = 0
            hits = qa.search(scope, case['query'])
            if _hits_match_case(hits, case):
                l2_matched += 1
            store.wait_lexical_warmup(timeout=5.0)
        l2_recall = l2_matched / len(cases)

        assert l1_recall >= 0.85, (
            f'Upgraded L1 recall@10={l1_recall:.3f} (<0.85), baseline={baseline_recall:.3f}, missed={l1_missed}'
        )
        assert l2_recall >= 0.85, (
            f'Upgraded L2 recall@10={l2_recall:.3f} (<0.85), baseline={baseline_recall:.3f}'
        )
        assert l1_recall == l2_recall, f'L1 ({l1_recall:.3f}) != L2 ({l2_recall:.3f})'
        assert l1_recall > baseline_recall, (
            f'Upgraded recall@10 ({l1_recall:.3f}) did not improve over baseline ({baseline_recall:.3f})'
        )
    finally:
        store.close()
