"""Import legacy model settings once, after applying the catalog migration."""
import argparse
from contextlib import closing
import os
import sys

from ..core.config import load_environment
from ..core.llm_config import environment_llm
from ..repository.connection import resolve_dsn
from ..repository.core import Repository
from ..repository.model_profile_import import ModelProfileImportStore
from .llm_models import LLMKeyError
from .model_profiles import ModelProfiles


IMPORT_SOURCE = 'legacy-model-profiles-v1'
FINALIZE_SOURCE = 'legacy-model-profiles-v1-finalized'
CATALOG_MIGRATION_VERSION = 53


class LegacyImportError(RuntimeError):
    """A safe-to-display migration error."""


def _setting(key):
    return os.environ.get(key, '').strip()


def _dimension(value):
    try:
        dimension = int(value)
    except ValueError:
        raise LegacyImportError('原向量模型缺少有效的向量维度') from None
    if not 1 <= dimension <= 65536:
        raise LegacyImportError('原向量模型缺少有效的向量维度')
    return dimension


def _import_llms(catalog, migration):
    active, saved_count = migration.lock_legacy_llms()
    if saved_count:
        catalog.cipher._fernet()
        migration.copy_legacy_llms()
    config = environment_llm()
    if config.configured:
        catalog.create(kind='llm', ident=config.profile_id, name=config.name,
                       base_url=config.base_url, model=config.model, api_key=config.api_key)
        if active is None:
            active = config.profile_id
    return active, saved_count + int(config.configured)


def _import_ocr(catalog):
    active = _setting('KG_IMAGE_OCR_BACKEND') == 'remote'
    url = _setting('KG_IMAGE_OCR_URL')
    protocol = _setting('KG_IMAGE_OCR_PROTOCOL').lower() or 'blocks'
    key = _setting('KG_IMAGE_OCR_API_KEY')
    if not url or (protocol == 'deepseek-chat' and not key):
        if active:
            raise LegacyImportError('原外部 OCR 配置缺少接口地址或所需凭据')
        return None, active
    timeout = _setting('KG_IMAGE_OCR_TIMEOUT_SECONDS')
    row = catalog.create(kind='ocr', name='原外部 OCR', base_url=url,
                         model=_setting('KG_IMAGE_OCR_MODEL'), api_key=key, protocol=protocol,
                         settings={'timeout': timeout} if timeout else None)
    return row['id'], active


def _import_embedding(catalog):
    active = _setting('KG_EMBEDDING_BACKEND') == 'openai'
    url = _setting('KG_EMBEDDING_BASE_URL').rstrip('/')
    model = _setting('KG_EMBEDDING_MODEL')
    key = _setting('KG_EMBEDDING_API_KEY')
    if not (url and model and key):
        if active:
            raise LegacyImportError('原外部向量配置缺少接口地址、模型名或凭据')
        return None, active
    dimension = _dimension(_setting('KG_EMBEDDING_DIMENSION') or _setting('KG_MILVUS_DIM'))
    # Keep the identity already written to old index generations and caches.
    settings = {'legacy_identity': f'openai:{url}:{model}'}
    if _setting('KG_EMBEDDING_LOCAL_FALLBACK').lower() in {'1', 'true', 'yes', 'on'}:
        settings['local_fallback'] = True
    row = catalog.create(kind='embedding', name='原外部向量模型', base_url=url,
                         model=model, api_key=key, dimension=dimension, settings=settings)
    return catalog.resolve_id(row['id']), active


def _bind_embedding(repo, store, project_id, profile, *, selected):
    binding = store.binding(project_id, 'embedding', lock=True)
    if binding['model_id'] == profile.id:
        return False
    cursor = repo.projections.cursor(project_id, 'milvus') or {}
    rebuild = cursor.get('rebuild_state') or {}
    index = rebuild.get('serving_index') or rebuild
    has_index = bool(index.get('index_version') or cursor.get('active_destination'))
    compatible = has_index and index.get('embedding_model') == profile.settings['legacy_identity']
    if not selected and not compatible:
        return False
    fixed = _setting('KG_MILVUS_DIM')
    known_dims = [value for value in (index.get('dim') if has_index else None, fixed) if value]
    if any(_dimension(str(value)) != profile.dimension for value in known_dims):
        raise LegacyImportError('原外部向量模型的维度与项目检索索引不兼容')
    pending = has_index and not compatible
    store.select(project_id, 'embedding', profile.id, pending=pending)
    return pending


def _target_id(migration, project_name):
    targets = migration.target_ids(project_name)
    if len(targets) != 1:
        detail = '找不到完全同名的目标项目' if not targets else '目标项目名称不唯一'
        raise LegacyImportError(detail)
    return targets[0]


def _purge_legacy(migration):
    if not migration.claim(FINALIZE_SOURCE):
        return False
    migration.lock_legacy_llms()
    if not migration.legacy_llms_match_catalog():
        raise LegacyImportError('旧模型在导入后有变更，请先核对模型库中保存的版本')
    migration.remove_copied_llms()
    return True


def finalize_legacy_profiles(repository, project_name):
    """Purge legacy rows only after a successful import and a stopped legacy service."""
    with repository.unit_of_work():
        migration = ModelProfileImportStore(repository)
        _target_id(migration, project_name)
        if not migration.has_receipt(IMPORT_SOURCE):
            raise LegacyImportError('请先完成旧模型配置导入')
        return _purge_legacy(migration)


def import_model_profiles(repository, project_name, *, keep_legacy=False):
    """Bind migrated profiles; optionally leave the existing runtime's rows available."""
    with repository.unit_of_work():
        migration = ModelProfileImportStore(repository)
        target = _target_id(migration, project_name)
        if not migration.claim(IMPORT_SOURCE):
            return {'imported': False, 'project_id': target}

        catalog = ModelProfiles(repository)
        llm, llm_count = _import_llms(catalog, migration)
        ocr, ocr_active = _import_ocr(catalog)
        embedding, embedding_active = _import_embedding(catalog)

        pending = False
        for project_id in migration.legacy_project_ids(target, CATALOG_MIGRATION_VERSION):
            explicit_target = project_id == target
            bindings = catalog.store.bindings(project_id)
            if llm and (explicit_target or 'llm' not in bindings):
                catalog.store.select(project_id, 'llm', llm)
            if ocr and (explicit_target or (ocr_active and bindings['ocr']['model_id'] == 'local-ocr')):
                catalog.store.select(project_id, 'ocr', ocr)
            old_embedding = bindings['embedding']
            default_vector = old_embedding['model_id'] == 'local-embedding' and not old_embedding['pending_model_id']
            if embedding and (explicit_target or default_vector):
                staged = _bind_embedding(repository, catalog.store, project_id, embedding,
                                         selected=explicit_target or embedding_active)
                pending = pending or (explicit_target and staged)

        if not keep_legacy:
            _purge_legacy(migration)
        return {'imported': True, 'project_id': target, 'embedding_pending': pending,
                'profiles': llm_count + int(ocr is not None) + int(embedding is not None)}


def main(argv=None):
    parser = argparse.ArgumentParser(description='一次性导入旧模型配置并绑定指定项目')
    parser.add_argument('--project', required=True, help='现有目标项目的完整名称')
    phases = parser.add_mutually_exclusive_group()
    phases.add_argument('--keep-legacy', action='store_true', help='导入时保留仍供旧服务使用的配置')
    phases.add_argument('--finalize-legacy', action='store_true', help='确认旧服务已停止后清除已迁移的旧配置')
    args = parser.parse_args(argv)
    try:
        load_environment()
        with closing(Repository(resolve_dsn())) as repository:
            if args.finalize_legacy:
                removed = finalize_legacy_profiles(repository, args.project)
                print('已清除旧模型配置。' if removed else '旧模型配置已清除。')
                return 0
            receipt = import_model_profiles(repository, args.project, keep_legacy=args.keep_legacy)
    except LegacyImportError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except LLMKeyError:
        print('模型凭据无法解密，请检查部署的加密密钥。', file=sys.stderr)
        return 1
    except Exception:
        # Driver errors can contain connection settings or SQL data.
        print('旧模型配置导入失败。请检查数据库迁移版本、连接与旧模型配置。', file=sys.stderr)
        return 1
    if not receipt['imported']:
        print('旧模型配置已导入。')
        return 0
    print(f"已导入 {receipt['profiles']} 个模型配置。目标项目 ID {receipt['project_id']}。")
    if args.keep_legacy:
        print('旧配置已保留，可继续供旧服务使用。')
    if receipt['embedding_pending']:
        print('目标项目的向量模型将在索引重建成功后切换。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
