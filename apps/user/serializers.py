from rest_framework import serializers
from django.contrib.auth import get_user_model
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from django.contrib.auth import authenticate

User = get_user_model()

class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'nickname', 'email', 'avatar', 'bio', 'role', 'permissions', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']
    
    def to_representation(self, instance):
        data = super().to_representation(instance)
        # 确保 permissions 字段始终返回列表
        if 'permissions' in data and not isinstance(data['permissions'], list):
            data['permissions'] = []
        return data


class PublicUserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['nickname', 'avatar']

class UserLoginSerializer(serializers.Serializer):
    username = serializers.CharField()
    password = serializers.CharField(write_only=True)
    # 验证码字段设为可选，缺失时由登录视图返回明确的 428 业务响应。
    captcha_id = serializers.CharField(required=False, allow_blank=True, max_length=128)
    captcha_x = serializers.IntegerField(required=False)


class TwoFactorVerifySerializer(serializers.Serializer):
    token = serializers.CharField(max_length=128)
    code = serializers.CharField(max_length=16)


class TwoFactorEnableSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=16)


class TwoFactorDisableSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True)

class UserRegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=6, max_length=20)
    confirm_password = serializers.CharField(write_only=True, min_length=6, max_length=20)
    
    class Meta:
        model = User
        fields = ['username', 'password', 'confirm_password', 'nickname', 'email']
        extra_kwargs = {
            'username': {'min_length': 4, 'max_length': 20},
            'nickname': {'required': False},
            'email': {'required': False}
        }
    
    def validate(self, attrs):
        if attrs['password'] != attrs['confirm_password']:
            raise serializers.ValidationError('两次输入的密码不一致')
        return attrs
    
    def validate_username(self, value):
        if User.objects.filter(username=value).exists():
            raise serializers.ValidationError('用户名已存在')
        return value
    
    def validate_email(self, value):
        if value and User.objects.filter(email=value).exists():
            raise serializers.ValidationError('邮箱已被注册')
        return value
    
    def create(self, validated_data):
        validated_data.pop('confirm_password')
        user = User.objects.create_user(**validated_data)
        return user

class UserProfileSerializer(serializers.ModelSerializer):
    # Uploaded avatars are stored as relative /media/ paths. Django's
    # URLField only accepts absolute URLs, which incorrectly rejects a
    # profile update when the existing avatar is submitted unchanged.
    avatar = serializers.CharField(required=False, allow_blank=True, max_length=200)

    class Meta:
        model = User
        fields = ['username', 'nickname', 'email', 'bio', 'avatar']

    def validate_username(self, value):
        value = value.strip()
        if len(value) < 4:
            raise serializers.ValidationError('用户名不能少于 4 个字符')
        if User.objects.filter(username=value).exclude(pk=self.instance.pk).exists():
            raise serializers.ValidationError('用户名已存在')
        return value

class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(required=True)
    new_password = serializers.CharField(required=True)

class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    @classmethod
    def get_token(cls, user):
        token = super().get_token(user)
        token['username'] = user.username
        token['role'] = user.role
        token['permissions'] = user.permissions
        return token
