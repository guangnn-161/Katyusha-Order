class ACEError(Exception):
    status_code=400
    code="ace_error"
    retryable=False
    def __init__(self,message:str,*,details:dict|None=None):
        super().__init__(message);self.details=details or {}

class ValidationFailure(ACEError): code="validation_failure"; status_code=422
class AuthenticationFailure(ACEError): code="authentication_failure"; status_code=401
class RateLimitFailure(ACEError): code="rate_limit"; status_code=429; retryable=True
class TransientPlatformFailure(ACEError): code="platform_transient"; status_code=503; retryable=True
class DeterministicRejection(ACEError): code="platform_rejection"; status_code=422
class EvidenceUnavailable(ACEError): code="evidence_unavailable"; status_code=409
class ConflictFailure(ACEError): code="conflict"; status_code=409
