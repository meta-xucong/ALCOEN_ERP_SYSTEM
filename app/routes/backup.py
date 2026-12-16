"""
数据备份路由 - 超级管理员、总经理和总经理助理专用
提供ERP系统完整数据备份下载功能
"""
import os
from datetime import datetime
from flask import Blueprint, Response, render_template, flash, redirect, url_for, current_app, session, request
from functools import wraps
from flask import g
from app.services.backup_service import BackupError, create_download

backup_bp = Blueprint('backup', __name__, url_prefix='/backup')


def backup_admin_required(f):
    """要求用户必须是超级管理员、总经理或总经理助理。"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('auth.login', next=request.url))
        
        from app.models import User
        user = User.query.get(session['user_id'])
        
        allowed_role_codes = {'general_manager', 'gm_assistant'}
        if not user or not (
            user.is_superadmin
            or (user.role and user.role.code in allowed_role_codes)
        ):
            flash('需要管理员权限', 'error')
            return redirect(url_for('main.index'))
        
        g.current_user = user
        return f(*args, **kwargs)
    return decorated_function


def get_backup_directory():
    """获取备份文件存放目录"""
    backup_dir = os.path.join(current_app.root_path, '..', 'backups')
    os.makedirs(backup_dir, exist_ok=True)
    return backup_dir


def get_data_directory():
    """获取数据目录"""
    return os.path.join(current_app.root_path, '..', 'data')


def get_uploads_directory():
    """获取上传文件目录"""
    return os.path.join(current_app.root_path, '..', 'static', 'uploads')


def get_exports_directory():
    """获取导出文件目录"""
    return os.path.join(current_app.root_path, '..', 'exports')


@backup_bp.route('/')
@backup_admin_required
def backup_page():
    """数据备份页面"""
    # 获取各目录信息
    data_dir = get_data_directory()
    uploads_dir = get_uploads_directory()
    exports_dir = get_exports_directory()
    
    # 计算各目录大小
    data_size = get_directory_size(data_dir) if os.path.exists(data_dir) else 0
    uploads_size = get_directory_size(uploads_dir) if os.path.exists(uploads_dir) else 0
    exports_size = get_directory_size(exports_dir) if os.path.exists(exports_dir) else 0
    total_size = data_size + uploads_size + exports_size
    
    # 获取文件数量统计
    data_files = count_files(data_dir) if os.path.exists(data_dir) else 0
    uploads_files = count_files(uploads_dir) if os.path.exists(uploads_dir) else 0
    exports_files = count_files(exports_dir) if os.path.exists(exports_dir) else 0
    total_files = data_files + uploads_files + exports_files
    
    return render_template('backup/index.html',
                         data_size=format_size(data_size),
                         uploads_size=format_size(uploads_size),
                         exports_size=format_size(exports_size),
                         total_size=format_size(total_size),
                         data_files=data_files,
                         uploads_files=uploads_files,
                         exports_files=exports_files,
                         total_files=total_files)


@backup_bp.route('/download')
@backup_admin_required
def download_backup():
    """Generate one temporary backup and remove it after the download closes."""
    try:
        archive, lock = create_download(
            get_backup_directory(), get_data_directory(),
            get_uploads_directory(), get_exports_directory(),
        )
    except BackupError as exc:
        flash(str(exc), 'error')
        return redirect(url_for('backup.backup_page'))
    except Exception:
        current_app.logger.exception('Backup creation failed')
        flash('备份失败，请联系管理员查看日志。', 'error')
        return redirect(url_for('backup.backup_page'))

    def cleanup():
        try:
            if os.path.exists(archive):
                os.unlink(archive)
        finally:
            lock.close()

    def stream():
        try:
            with open(archive, 'rb') as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            cleanup()

    try:
        filename = 'erp_backup_' + datetime.now().strftime('%Y%m%d_%H%M%S') + '.zip'
        response = Response(stream(), mimetype='application/zip')
        response.headers['Content-Disposition'] = f'attachment; filename="{filename}"'
        response.headers['Content-Length'] = os.path.getsize(archive)
        response.call_on_close(cleanup)
        return response
    except BaseException:
        cleanup()
        raise


@backup_bp.route('/cleanup', methods=['POST'])
@backup_admin_required
def cleanup_backups():
    """清理旧的备份文件"""
    try:
        backup_dir = get_backup_directory()
        if os.path.exists(backup_dir):
            # Preserve the three most recent legacy backups regardless of age.
            now = datetime.now()
            deleted_count = 0
            candidates = [os.path.join(backup_dir, name) for name in os.listdir(backup_dir)
                          if name.startswith('erp_backup_') and name.endswith('.zip')]
            candidates = [path for path in candidates if os.path.isfile(path) and not os.path.islink(path)]
            candidates.sort(key=os.path.getmtime, reverse=True)
            for file_path in candidates[3:]:
                file_time = datetime.fromtimestamp(os.path.getmtime(file_path))
                if (now - file_time).days > 7:
                    os.remove(file_path)
                    deleted_count += 1
            
            flash(f'已清理 {deleted_count} 个旧备份文件', 'success')
        else:
            flash('备份目录不存在', 'info')
            
    except Exception as e:
        flash(f'清理失败: {str(e)}', 'error')
    
    return redirect(url_for('backup.backup_page'))


def get_directory_size(path):
    """计算目录大小（字节）"""
    total = 0
    for dirpath, dirnames, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if os.path.exists(fp):
                total += os.path.getsize(fp)
    return total


def count_files(path):
    """计算目录中的文件数量"""
    count = 0
    for dirpath, dirnames, filenames in os.walk(path):
        count += len(filenames)
    return count


def format_size(size_bytes):
    """格式化文件大小显示"""
    if size_bytes == 0:
        return '0 B'
    
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    unit_index = 0
    size = float(size_bytes)
    
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    
    if unit_index == 0:
        return f'{int(size)} {units[unit_index]}'
    else:
        return f'{size:.2f} {units[unit_index]}'
