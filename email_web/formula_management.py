"""Scoped formula quotas and metadata; no image/result/key disclosure."""
from datetime import datetime,timedelta

from flask import Blueprint, abort, current_app, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload


def member_scope():
    from models import User,SYSTEM_ADMIN_USERNAME
    query=User.query.filter(User.role.in_(['user','admin']),User.username!=SYSTEM_ADMIN_USERNAME)
    if not current_user.is_system_admin:
        query=query.filter(User.role=='user',User.parent_admin_id.in_(current_user.managed_owner_ids()))
    return query


def create_blueprint(limiter):
    bp=Blueprint('formula_management',__name__)

    @bp.before_request
    @login_required
    def authorize():
        if not current_user.is_system_admin:abort(403)
        if not current_app.config.get('MODULE_MANAGEMENT_ENABLED',True):abort(404)

    @bp.get('/admin/modules/formula')
    def page():
        from formula_service import day_at,utcnow,DAILY_LIMIT,MODEL,enabled
        from models import User,FormulaDailyUsage,FormulaRecognition,db
        now=utcnow();day=day_at(now)
        query=member_scope()
        search=(request.args.get('q') or '').strip()[:120]
        if search:
            query=query.filter(or_(User.username.contains(search,autoescape=True),User.display_name.contains(search,autoescape=True),User.note.contains(search,autoescape=True)))
        pagination=query.options(joinedload(User.parent_admin)).order_by(User.username,User.id).paginate(
            page=max(1,request.args.get('page',1,type=int) or 1),per_page=50,error_out=False)
        ids=[user.id for user in pagination.items]
        usage={row.user_id:row.used for row in FormulaDailyUsage.query.filter(FormulaDailyUsage.user_id.in_(ids),FormulaDailyUsage.usage_date==day)}
        rows=db.session.query(FormulaRecognition.user_id,FormulaRecognition.status,func.count(FormulaRecognition.id)).filter(
            FormulaRecognition.user_id.in_(ids),FormulaRecognition.created_at>=now-timedelta(days=30)).group_by(FormulaRecognition.user_id,FormulaRecognition.status).all()
        counts={}
        for uid,status,count in rows:counts.setdefault(uid,{})[status]=count
        allowed_ids=member_scope().with_entities(User.id)
        # Explicit column projection: no result_json, image hashes, request IDs,
        # credentials, raw provider exceptions or other users' data in the UI.
        recent=db.session.query(FormulaRecognition.id,FormulaRecognition.user_id,User.username,User.display_name,
            FormulaRecognition.status,FormulaRecognition.created_at,FormulaRecognition.updated_at).join(User).filter(
                FormulaRecognition.user_id.in_(allowed_ids)).order_by(FormulaRecognition.created_at.desc(),FormulaRecognition.id.desc()).limit(50).all()
        import os
        return render_template('formula_management.html',users=pagination.items,pagination=pagination,search=search,
            usage=usage,counts=counts,recent=recent,default_limit=DAILY_LIMIT,date=day,
            max_limit=200 if current_user.is_system_admin else DAILY_LIMIT,model=MODEL,
            service_ready=enabled() and bool(os.environ.get('FORMULA_API_KEY')))

    @bp.post('/admin/formula/quota/bulk')
    @limiter.limit('30 per minute')
    def update_quota():
        from models import db,User,LogManager,FormulaDailyUsage
        from formula_service import LOCK_ID,DAILY_LIMIT,day_at,utcnow
        data=request.get_json(silent=True)
        if not isinstance(data,dict) or 'limit' not in data or set(data)-{'user_ids','limit'}:
            return jsonify(error='请求参数无效。'),400
        ids=data.get('user_ids');value=data.get('limit')
        if not isinstance(ids,list) or not 1<=len(ids)<=200 or any(type(id_) is not int or not 0<id_<=2**63-1 for id_ in ids):
            return jsonify(error='请选择1至200名有效成员。'),400
        maximum=200 if current_user.is_system_admin else DAILY_LIMIT
        if value is not None and (type(value) is not int or not 0<=value<=maximum):
            return jsonify(error=f'每日额度应为0至{maximum}张，或恢复默认。'),400
        ids=sorted(set(ids))
        # Same lock order as reserve()/finish(); changing a policy never resets
        # a usage counter or refunds an in-flight request.
        if db.engine.dialect.name=='postgresql':
            from sqlalchemy import text
            db.session.execute(text('SELECT pg_advisory_xact_lock(:id)'),{'id':LOCK_ID})
        users=member_scope().filter(User.id.in_(ids)).order_by(User.id).with_for_update().all()
        if len(users)!=len(ids):
            db.session.rollback();return jsonify(error='名单含有不存在或不在管理范围内的成员，未修改任何额度。'),403
        changed=0
        previous=[]
        for user in users:
            if user.formula_daily_limit!=value:
                previous.append(f'{user.id}:{user.formula_daily_limit if user.formula_daily_limit is not None else "默认"}')
                user.formula_daily_limit=value;changed+=1
        if changed:
            LogManager.add_log(current_user._get_current_object(),action='formula_quota_bulk',status='success',
                message=f'批量设置公式每日额度：{changed}人；新值{value if value is not None else f"默认{DAILY_LIMIT}"}；原值'+','.join(previous),commit=False)
        effective=DAILY_LIMIT if value is None else value
        day=day_at(utcnow())
        used={row.user_id:row.used for row in FormulaDailyUsage.query.filter(
            FormulaDailyUsage.user_id.in_(ids),FormulaDailyUsage.usage_date==day)}
        quotas=[{'user_id':id_,'used':used.get(id_,0),'remaining':max(0,effective-used.get(id_,0))} for id_ in ids]
        db.session.commit()
        return jsonify(updated=ids,changed=changed,limit=value,effective_limit=DAILY_LIMIT if value is None else value,
            quotas=quotas,date=day.isoformat(),
            message=f'已保存{len(ids)}名成员的额度，变更{changed}人；当天已用次数保留。')

    return bp
