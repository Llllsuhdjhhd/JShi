"""Inspect, copy or restore an offline profile. Never edit the original history."""
import argparse
import json
from pathlib import Path

from .core import archive


def main(argv=None):
    parser = argparse.ArgumentParser(description='匠石本地档案工具。只在停写后制作副本，不覆盖任何已有目录。')
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('audit', help='只读盘点').add_argument('root', type=Path)
    commands.add_parser('keygen', help='生成独立密钥，不覆盖已有文件').add_argument('path', type=Path)
    for name in ('trial', 'backup', 'restore'):
        command = commands.add_parser(name)
        command.add_argument('package' if name == 'restore' else 'source', type=Path)
        command.add_argument('destination', type=Path)
        if name != 'trial':
            command.add_argument('--key', required=True, type=Path)
        if name == 'backup':
            command.add_argument('--full', action='store_true', help='原样灾备，可能包括凭据、测试和诊断')
            command.add_argument('--omit-media', dest='include_media', action='store_false',
                                 help='不复制独立媒体库和环境场像素。不能作为匿名化导出')
        if name == 'trial':
            command.add_argument('--include-media', action='store_true')
        if name == 'restore':
            command.add_argument('--authority', required=True, type=Path, help='同一档案的最新撤回清单所在数据根')
    review = commands.add_parser('review-sources', help='只读核对指定历史记录的用途、经历和入库编号')
    review.add_argument('root', type=Path)
    review.add_argument('--subject', required=True)
    review.add_argument('--record-id', action='append', dest='records', required=True)
    selected = commands.add_parser('experience-export', help='按编号加密导出有效经验，仅供复核')
    selected.add_argument('root', type=Path)
    selected.add_argument('destination', type=Path)
    selected.add_argument('--key', required=True, type=Path)
    selected.add_argument('--subject', required=True)
    selected.add_argument('--entry', action='append', dest='entries', required=True)
    rebuilt = commands.add_parser('register-rebuilt', help='登记核验过的独立重建库。默认只预览')
    rebuilt.add_argument('root', type=Path)
    rebuilt.add_argument('module')
    rebuilt.add_argument('--data-dir', required=True, type=Path, help='档案内的新库目录，相对档案根解析')
    rebuilt.add_argument('--seed', required=True, type=int, help='已核实的接管序号')
    rebuilt.add_argument('--apply', action='store_true')
    from .core.exchange import ISSUES, exchange, handoff
    review = commands.add_parser('review', help='只读核对 300/400 回忆、待办、交付机会与工程题')
    review.add_argument('root', type=Path)
    review.add_argument('--subject', required=True)
    review.add_argument('--limit', type=int, default=50)
    review.add_argument('--anchor-sequence', type=int, help='按周期样本的入口序号，在当前窗口重新核对该机会')
    review.add_argument('--record-id', help='本次抽样中的组装回执编号，配合 --expected 使用')
    review.add_argument('--expected', help='经独立核实本轮应出现的回忆或经验编号')
    inquiry = commands.add_parser('inquiry', help='只读抽查回忆入口、候选位次和原预算，不启动模型')
    inquiry.add_argument('root', type=Path)
    inquiry.add_argument('--subject', required=True)
    inquiry.add_argument('--limit', type=int, default=24)
    inquiry.add_argument('--seed', type=int, default=0)
    inquiry.add_argument('--anchor-sequence', type=int)
    inquiry.add_argument('--record-id')
    inquiry.add_argument('--expected', help='独立核实的原件编号，只针对指定的组装回执')
    l0 = commands.add_parser('recall-report', help='400 只读统计、逐例损失与单因素组装对照')
    l0.add_argument('root', type=Path)
    l0.add_argument('--subject', required=True)
    l0.add_argument('--limit', type=int, default=100)
    l0.add_argument('--labels', type=Path, help='按入口、修订和组装回执核对的独立依据 JSON')
    for name in ('exchange', 'handoff'):
        command = commands.add_parser(name)
        command.add_argument('root', type=Path)
        command.add_argument('--subject', required=True)
        if name == 'handoff':
            command.add_argument('--record-id', required=True, help='已复核的 introspection_done 回执编号')
            command.add_argument('--issue', choices=ISSUES, required=True)
            command.add_argument('--apply', action='store_true')
        else:
            command.add_argument('--limit', type=int, default=50)
    options = vars(parser.parse_args(argv))
    action = options.pop('command')
    try:
        from .memory.modules import register_rebuilt_store
        from .core.lineage import review_sources
        from .effectiveness.review import review as review_status
        if action == 'recall-report':
            from .effectiveness.recall_review import report
            result = report(**options)
        elif action == 'inquiry':
            from .reflection.inquiry_replay import audit as inquiry_audit
            result = inquiry_audit(**options)
        elif action == 'experience-export':
            from .core.experience_export import export_experience
            result = export_experience(**options)
        else:
            result = {
                'review-sources': review_sources, 'exchange': exchange, 'handoff': handoff, 'review': review_status,
                'register-rebuilt': register_rebuilt_store, 'audit': archive.audit,
                'keygen': archive.new_key, 'trial': archive.trial,
                'backup': archive.backup, 'restore': archive.restore,
            }[action](**options)
    except ImportError as exc:
        parser.error(f'缺少备份或记忆库依赖，请检查安装选项。{exc.name}')
    except Exception as exc:
        parser.error(str(exc) or '备份损坏或密钥不匹配')
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
