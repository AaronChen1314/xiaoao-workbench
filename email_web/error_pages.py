"""Safe HTTP error presentation, independent of user/database availability."""
import os

from flask import current_app, jsonify, render_template, request
from werkzeug.exceptions import HTTPException


MESSAGES = {
    400: ('请求未完成', '请检查填写内容，或刷新页面后重试。'),
    401: ('请先登录', '登录后即可继续使用。'),
    403: ('暂时无法访问', '当前账号没有此项操作权限。'),
    404: ('页面未找到', '地址可能已变更，请从工作台重新进入。'),
    405: ('操作方式不支持', '请返回页面，使用页面上的操作按钮。'),
    413: ('文件过大', '请缩小文件或分批上传后重试。'),
    429: ('操作较频繁', '请稍后重试。'),
    500: ('服务暂时不可用', '若刚提交过预约，请先查看会议记录，避免重复提交。'),
    502: ('服务暂时不可用', '请稍后重试。'),
    503: ('服务暂时不可用', '请稍后重试。'),
    504: ('请求超时', '若刚提交过预约，请先查看会议记录，避免重复提交。'),
}


def render_http_error(error, *, csrf=False):
    # Keep status and protocol headers such as Allow / Retry-After. Never show
    # exception descriptions, request bodies, paths or upstream error text.
    response = error.get_response()
    if not current_app.config.get('FRIENDLY_ERROR_PAGES_ENABLED', True):
        return response
    status = error.code or 500
    title, message = MESSAGES.get(status, ('请求未完成', '请返回工作台后重试。'))
    if csrf:
        title, message = '页面已过期', '请刷新页面后再操作；若刚提交过预约，请先查看会议记录。'
    wants_json = (request.path.startswith('/api/') or request.is_json or
        request.accept_mimetypes.best_match(['text/html', 'application/json']) == 'application/json')
    if wants_json:
        response.set_data(jsonify(error=message, message=message, code=status).get_data())
        response.content_type = 'application/json'
    else:
        # Standalone template: rendering a DB outage must not load current_user,
        # generate a CSRF token, or access a second database-backed navigation.
        response.set_data(render_template('http_error.html', status=status, title=title, message=message))
        response.content_type = 'text/html; charset=utf-8'
    response.headers['Cache-Control'] = 'private, no-store'
    response.vary.add('Cookie')
    return response


def register(app):
    app.config['FRIENDLY_ERROR_PAGES_ENABLED'] = os.environ.get('FRIENDLY_ERROR_PAGES_ENABLED', 'true').lower() == 'true'
    app.register_error_handler(HTTPException, render_http_error)
