
# middleware.py

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.utils.cache import patch_vary_headers
from django.utils.deprecation import MiddlewareMixin
from account.models import User, AgentProfile, SiteSettings
import logging
from rest_framework import status

logger = logging.getLogger(__name__)


class SubdomainMiddleware(MiddlewareMixin):
    """
    Secure subdomain middleware with header-based detection.
    Prioritizes X-Subdomain header over host-based detection.
    """
    
    # Skip these paths (no subdomain validation needed)
    SKIP_PATHS = [
        '/accounts/auth/',  # Authentication endpoints
        '/data/webhook/',  # Webhook endpoints
        '/admin/',  # Django admin
        '/health/',
        '/static/',
        '/media/',
    ]
    
    def process_request(self, request):
        # Every request gets an explicit context so a main-site request can
        # never inherit or accidentally reuse storefront-specific state.
        request.subdomain_context = None
        request.context_user = None
        request.context_type = None
        request.context_profile = None
        request.context_subdomain = None

        # Skip certain paths
        for path in self.SKIP_PATHS:
            if request.path.startswith(path):
                request.subdomain_context = None
                return None

        # ============================================================
        # 🔥 STEP 1: Try to get subdomain from header (PRIORITY)
        # ============================================================
        subdomain = request.headers.get('X-Subdomain')
        if subdomain:
            subdomain = subdomain.strip().lower()
        
        if subdomain:
            logger.debug(f"🔵 Subdomain from header: {subdomain}")
        
        # ============================================================
        # STEP 2: Fallback to host-based detection
        # ============================================================
        if not subdomain:
            host = request.get_host().split(':')[0]
            domain = settings.DOMAIN_NAME
            
            logger.debug(f"🔵 Host: {host}, Domain: {domain}")
            logger.debug(f"🔵 Path: {request.path}")
            
            # Check if it's a main site
            if host == domain or host == f'www.{domain}':
                request.subdomain_context = None
                return None
            
            # Check if it's a subdomain
            if host.endswith(f'.{domain}'):
                subdomain = host.replace(f'.{domain}', '')
                logger.debug(f"🔵 Subdomain from host: {subdomain}")
            else:
                request.subdomain_context = None
                return None
        
        # ============================================================
        # STEP 3: Validate subdomain
        # ============================================================
        if subdomain:
            # Skip reserved subdomains
            if subdomain in settings.ALLOWED_SUBDOMAINS:
                logger.debug(f"🔵 Reserved subdomain: {subdomain}")
                request.subdomain_context = None
                return None
            
            # Validate and get context
            context = self.get_subdomain_context(subdomain)
            
            if context:
                # Attach context to request
                request.subdomain_context = context
                request.context_user = context.get('user')
                request.context_type = context.get('type')
                request.context_profile = context.get('profile')
                request.context_subdomain = subdomain
                if request.context_user and request.context_profile:
                    request.context_user._storefront_profile = request.context_profile
                    if request.context_profile.parent_agent_id:
                        request.context_user._storefront_parent_user = (
                            request.context_profile.parent_agent.user
                        )
                
                logger.info(f"✅ Valid subdomain: {subdomain} (User: {context.get('user').username if context.get('user') else 'None'})")
            else:
                # Invalid subdomain
                request.subdomain_context = None
                request.context_user = None
                request.context_type = None
                request.context_profile = None
                request.context_subdomain = None
                
                # Log for monitoring
                logger.warning(f"⚠️ Invalid subdomain accessed: {subdomain}")
                
                # Option 1: Block the request
                # return JsonResponse({
                #     'status': 'error',
                #     'message': f'Invalid subdomain: {subdomain}'
                # }, status=status.HTTP_404_NOT_FOUND)
                
                # Option 2: Allow with warning (current behavior)
                return None
        
        return None
    
    def get_subdomain_context(self, subdomain):
        """
        Get subdomain context with caching.
        Returns dict or None.
        """
        # Check cache first
        cache_key = f'subdomain_context_{subdomain}'
        cached = cache.get(cache_key)
        
        if cached:
            logger.debug(f"📦 Cache hit for: {subdomain}")
            return cached
        
        # Query database
        try:
            # First try to find by store_url (preferred)
            agent_profile = AgentProfile.objects.select_related(
                'user', 'parent_agent__user',
            ).get(
                store_url=subdomain,
                is_active=True,
                user__is_active=True
            )
            
            user = agent_profile.user
            user._storefront_profile = agent_profile
            if agent_profile.parent_agent_id:
                user._storefront_parent_user = agent_profile.parent_agent.user
            
            context = {
                'user': user,
                'type': user.role,
                'profile': agent_profile,
                'is_agent': user.role == 'AGENT',
                'is_sub_agent': user.role == 'SUB_AGENT',
                'subdomain': subdomain,
                'verified': True,
                'shop_name': agent_profile.shop_name,
                'parent_agent': agent_profile.parent_agent
            }
            
            # Cache for performance
            cache.set(cache_key, context, settings.SUBDOMAIN_CACHE_TTL)
            logger.debug(f"💾 Cached context for: {subdomain}")
            return context
            
        except AgentProfile.DoesNotExist:
            # Try to find by username (fallback)
            try:
                user = User.objects.select_related(
                    'agent_profile', 'agent_profile__parent_agent__user',
                ).get(
                    username=subdomain,
                    is_active=True,
                    role__in=['AGENT', 'SUB_AGENT']
                )
                
                profile = getattr(user, 'agent_profile', None)

                if profile is not None:
                    user._storefront_profile = profile
                    if profile.parent_agent_id:
                        user._storefront_parent_user = profile.parent_agent.user
                
                context = {
                    'user': user,
                    'type': user.role,
                    'profile': profile,
                    'is_agent': user.role == 'AGENT',
                    'is_sub_agent': user.role == 'SUB_AGENT',
                    'subdomain': subdomain,
                    'verified': True,
                    'shop_name': profile.shop_name if profile else None,
                    'parent_agent': profile.parent_agent if profile else None
                }
                
                cache.set(cache_key, context, settings.SUBDOMAIN_CACHE_TTL)
                logger.debug(f"💾 Cached context (username fallback) for: {subdomain}")
                return context
                
            except User.DoesNotExist:
                logger.warning(f"❌ User not found for subdomain: {subdomain}")
                return None
        
        except Exception as e:
            logger.error(f"❌ Error resolving subdomain {subdomain}: {e}")
            return None


class SecurityHeadersMiddleware(MiddlewareMixin):
    """
    Add security headers to all responses.
    """
    
    def process_response(self, request, response):
        # Prevent clickjacking
        response['X-Frame-Options'] = 'DENY'
        
        # Prevent MIME type sniffing
        response['X-Content-Type-Options'] = 'nosniff'
        
        # Enable XSS protection
        response['X-XSS-Protection'] = '1; mode=block'
        
        # Referrer policy
        response['Referrer-Policy'] = 'strict-origin-when-cross-origin'
        
        # Strict Transport Security (HTTPS only)
        if not settings.DEBUG:
            response['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
        
        # Content Security Policy
        csp = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "font-src 'self'; "
            "connect-src 'self' https:; "
        )
        response['Content-Security-Policy'] = csp
        
        # 🔥 Add subdomain info to response headers for debugging
        # The same URL can represent a different agent storefront. Preserve
        # that boundary in every browser/proxy cache as well as in Django.
        patch_vary_headers(response, ('X-Subdomain', 'Authorization'))

        context_subdomain = getattr(request, 'context_subdomain', None)
        if context_subdomain:
            response['X-Subdomain-Context'] = context_subdomain
        
        return response


class SubdomainRateLimitMiddleware(MiddlewareMixin):
    """
    Rate limit subdomain requests to prevent abuse.
    """
    
    RATE_LIMIT = 800  # Requests per minute
    WINDOW = 60  # Seconds
    
    def process_request(self, request):
        # Only apply to subdomain requests
        if not hasattr(request, 'subdomain_context') or not request.subdomain_context:
            return None
        
        # Get client IP
        ip = self.get_client_ip(request)
        subdomain = request.subdomain_context.get('subdomain')
        
        # Rate limit key
        key = f'rate_limit_{subdomain}_{ip}'
        
        # Get current count
        count = cache.get(key, 0)
        
        if count >= self.RATE_LIMIT:
            logger.warning(f"🚫 Rate limit exceeded for {subdomain} from IP {ip}")
            return JsonResponse({
                'status': 'error',
                'message': 'Rate limit exceeded. Please try again later.'
            }, status=status.HTTP_429_TOO_MANY_REQUESTS)
        
        # Increment count
        cache.set(key, count + 1, self.WINDOW)
        
        return None
    
    def get_client_ip(self, request):
        """Get client IP address from request."""
        x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
        if x_forwarded_for:
            ip = x_forwarded_for.split(',')[0]
        else:
            ip = request.META.get('REMOTE_ADDR')
        return ip


# ============================================================
# 🔥 REGISTRATION FEE MIDDLEWARE
# ============================================================

class RegistrationFeeMiddleware(MiddlewareMixin):
    """
    Check if agent/sub-agent has paid registration fee.
    Blocks access to protected endpoints if fee is not paid.
    """
    
    # Skip these paths (no registration fee check needed)
    SKIP_PATHS = [
        '/accounts/auth/',  # Authentication endpoints
        '/data/webhook/',  # Webhook endpoints
        '/accounts/registration/',  # Registration endpoints
        '/accounts/agent-by-store/',  # Agent check
        '/accounts/agent-from-host/',  # Agent from host
        '/admin/',  # Django admin
        '/health/',
        '/static/',
        '/media/',
    ]
    
    def process_request(self, request):
        # Skip certain paths
        for path in self.SKIP_PATHS:
            if request.path.startswith(path):
                return None
        
        # Skip if user is not authenticated
        if not request.user.is_authenticated:
            return None
        
        user = request.user
        
        # ✅ Skip if user is admin
        if user.role == User.Role.ADMIN:
            return None
        
        # ✅ Skip if user is customer (no registration fee required)
        if user.role == User.Role.CUSTOMER:
            return None
        
        # ✅ Check if user is agent or sub-agent
        if user.role not in [User.Role.AGENT, User.Role.SUB_AGENT]:
            return None
        
        # ✅ Check if user has an agent profile
        profile = getattr(user, 'agent_profile', None)
        if not profile:
            return None
        
        # ✅ Check if registration fee is paid
        if not profile.registration_fee_paid:
            # ✅ Allow access to registration payment endpoint only
            logger.warning(f"🚫 Registration fee not paid for user {user.id} ({user.username}) - Blocked from {request.path}")
            
            return JsonResponse({
                'status': 'error',
                'message': 'Registration fee not paid. Please complete your registration to access this feature.',
                'code': 'REGISTRATION_FEE_REQUIRED',
                'requires_fee': True,
                'fee_amount': str(profile.registration_fee_amount or SiteSettings.get_agent_fee()),
                'payment_url': '/accounts/registration/initiate-payment/',
                'status_url': '/accounts/registration/status/',
            }, status=status.HTTP_403_FORBIDDEN)
        
        return None


# ============================================================
# 🔥 OPTIONAL: Authentication Backend for Subdomains
# ============================================================

class SubdomainAuthenticationBackend:
    """
    Custom authentication backend that adds subdomain context to user.
    """
    
    def authenticate(self, request, username=None, password=None, **kwargs):
        # Standard authentication
        from django.contrib.auth import authenticate
        user = authenticate(username=username, password=password)
        
        if user and request:
            # Add subdomain context to user if available
            if hasattr(request, 'subdomain_context'):
                user._subdomain_context = request.subdomain_context
            
        return user
    
    def get_user(self, user_id):
        try:
            return User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return None

