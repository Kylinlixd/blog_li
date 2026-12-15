import re

from rest_framework import serializers
from .models import Comment
from apps.dynamic.models import Dynamic
from apps.user.models import User
from blog.request_utils import is_public_blog_request
from .device import parse_client_metadata


REJECTED_CONTENT_TERMS = (
    '杀人', '杀你', '砍死', '枪杀', '炸死', '血洗', '肢解', '虐杀',
    '强奸', '轮奸', '色情', '淫秽', '裸体', '裸聊', '黄片', '约炮',
    '操你妈', '操你媽', '操你母', '草泥马', '草泥馬', '你妈的', '你媽的',
    '妈的', '媽的', 'cnm', 'nmsl', 'fuck', 'motherfucker', 'porn', 'sex video',
)

REVIEW_CONTENT_TERMS = (
    '傻逼', '笨蛋', '白痴', '混蛋', '王八蛋', '狗屎', '垃圾', '废物', '蠢货', '贱人',
)

class CommentSerializer(serializers.ModelSerializer):
    dynamic_id = serializers.IntegerField(source='dynamic.id')
    avatar = serializers.SerializerMethodField()
    content = serializers.SerializerMethodField()
    parent_id = serializers.IntegerField(read_only=True)
    root_id = serializers.SerializerMethodField()
    reply_to_nickname = serializers.SerializerMethodField()
    reply_count = serializers.SerializerMethodField()
    is_unread = serializers.SerializerMethodField()
    
    class Meta:
        model = Comment
        fields = [
            'id', 'dynamic_id', 'content', 'nickname',
            'email', 'avatar', 'created_at', 'status', 'parent_id',
            'root_id', 'reply_to_nickname', 'reply_count', 'is_unread', 'website',
            'client_os', 'client_browser'
        ]
    
    def get_avatar(self, obj):
        if obj.author and obj.author.avatar:
            return obj.author.avatar
        return ''
    
    def get_content(self, obj):
        # 只有待审核状态的评论才添加审核中标记
        if obj.status == 'pending':
            return f"{obj.content}（审核中）"  # 使用中文括号，更美观
        # 已通过或已拒绝的评论直接返回原内容
        return obj.content

    def get_root_id(self, obj):
        current = obj
        visited = set()
        while current.parent_id and current.parent_id not in visited:
            visited.add(current.parent_id)
            current = current.parent
        return current.id

    def get_reply_to_nickname(self, obj):
        return obj.parent.nickname if obj.parent_id and obj.parent else ''

    def get_reply_count(self, obj):
        # 列表查询统一 annotate approved_reply_count，避免每行一次 COUNT；
        # 未走注解的调用方（如后台单条）退回原查询
        annotated = getattr(obj, 'approved_reply_count', None)
        if annotated is not None:
            return annotated
        return obj.replies.filter(status='approved').count()

    def get_is_unread(self, obj):
        return bool(getattr(obj, 'is_unread', False))


class PublicCommentSerializer(CommentSerializer):
    class Meta(CommentSerializer.Meta):
        fields = [
            'id', 'dynamic_id', 'content', 'nickname',
            'avatar', 'created_at', 'status', 'parent_id', 'root_id',
            'reply_to_nickname', 'reply_count', 'website',
            'client_os', 'client_browser'
        ]

class CommentCreateSerializer(serializers.ModelSerializer):
    dynamic_id = serializers.IntegerField(write_only=True)
    parent_id = serializers.IntegerField(write_only=True, required=False, allow_null=True)
    # 蜜罐字段：正常浏览器不会填写，机器人批量填充表单时会落入此字段。
    hp = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=100)
    
    class Meta:
        model = Comment
        fields = ['content', 'dynamic_id', 'nickname', 'email', 'website', 'parent_id', 'hp']
        extra_kwargs = {
            'content': {'max_length': 2000, 'allow_blank': False, 'trim_whitespace': True},
            'nickname': {'max_length': 50, 'allow_blank': True},
            'email': {'max_length': 254, 'allow_blank': True},
            'website': {'max_length': 500, 'allow_blank': True, 'required': False},
        }

    def validate_content(self, value):
        if is_public_blog_request(self.context['request']):
            normalized = re.sub(r'[\W_]+', '', value.casefold(), flags=re.UNICODE)
            if any(re.sub(r'[\W_]+', '', term.casefold(), flags=re.UNICODE) in normalized for term in REJECTED_CONTENT_TERMS):
                raise serializers.ValidationError('评论包含暴力、涉黄或其他违规内容，请规范言辞后重试。')
        return value

    def validate_website(self, value):
        # 该字段最终会渲染成访客可见的链接，仅放行 http(s)，
        # 阻断 javascript:/data: 等可执行协议的存储型 XSS。
        value = (value or '').strip()
        if not value:
            return ''
        if not value.lower().startswith(('http://', 'https://')):
            raise serializers.ValidationError('网址必须以 http:// 或 https:// 开头')
        return value

    def validate(self, attrs):
        # 蜜罐被填写视为自动化提交；直接拒绝且不写入任何数据。
        if (attrs.get('hp') or '').strip():
            raise serializers.ValidationError('评论提交失败，请稍后重试')
        attrs.pop('hp', None)
        parent_id = attrs.get('parent_id')
        dynamic_id = attrs.get('dynamic_id')
        if parent_id:
            try:
                parent = Comment.objects.get(
                    id=parent_id,
                    dynamic_id=dynamic_id,
                    status='approved',
                )
            except Comment.DoesNotExist:
                raise serializers.ValidationError({'parent_id': '回复目标不存在或暂不可见'})
            attrs['_parent'] = parent
        return attrs
    
    def create(self, validated_data):
        validated_data.pop('_parent', None)
        parent_id = validated_data.pop('parent_id', None)
        # 如果是前台请求，使用默认用户（游客）
        if is_public_blog_request(self.context['request']):
            dynamic_id = validated_data.pop('dynamic_id')
            try:
                validated_data['dynamic'] = Dynamic.objects.get(
                    id=dynamic_id,
                    status='published'
                )
            except Dynamic.DoesNotExist:
                raise serializers.ValidationError({'dynamic_id': '公开内容不存在'})

            if getattr(self.context['request'].user, 'is_authenticated', False):
                validated_data['author'] = self.context['request'].user
                if not validated_data.get('nickname'):
                    validated_data['nickname'] = (
                        self.context['request'].user.nickname
                        or self.context['request'].user.username
                    )
            else:
                default_user, _ = User.objects.get_or_create(
                    username='guest',
                    defaults={
                        'email': 'guest@example.com',
                        'is_active': False,
                        'role': 'guest'
                    }
                )
                validated_data['author'] = default_user
            
            # 自动审核逻辑
            content = validated_data.get('content', '')
            # 检查评论内容是否包含敏感词
            contains_sensitive = any(word in content for word in REVIEW_CONTENT_TERMS)
            
            if contains_sensitive:
                validated_data['status'] = 'pending'  # 包含敏感词，需要人工审核
            else:
                validated_data['status'] = 'approved'  # 不包含敏感词，自动通过
        else:
            validated_data['author'] = self.context['request'].user
            validated_data['status'] = 'pending'  # 后台创建的评论默认待审核

        user_agent = self.context['request'].META.get('HTTP_USER_AGENT', '')
        client_os, client_browser = parse_client_metadata(user_agent)
        validated_data['client_os'] = client_os
        validated_data['client_browser'] = client_browser
        
        if parent_id:
            validated_data['parent_id'] = parent_id
        return super().create(validated_data)

class CommentUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = Comment
        fields = ['content', 'status', 'nickname', 'email', 'website']
    
    def validate_status(self, value):
        if value not in ['pending', 'approved', 'rejected']:
            raise serializers.ValidationError("无效的状态值")
        return value
