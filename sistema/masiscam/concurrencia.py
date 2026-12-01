"""Reintentos acotados para deadlocks recuperables de PostgreSQL.

Reglas:
* Solo se reintenta ``deadlock_detected`` (40P01) y ``serialization_failure`` (40001).
* Solo cuando la función es la transacción más externa: dentro de otra transacción un reintento repetiría
  una operación a medias, así que el error se propaga a quien abrió la transacción.
* Se repite la operación transaccional COMPLETA (PostgreSQL ya revirtió la anterior). Cada operación
  es idempotente por clave (``_retry``/Auditoría) y verifica su resultado antes de volver a escribir.
* Nunca debe haber efectos externos irreversibles dentro de la función reintentada (Drive, correo, etc.):
  esos se encolan con ``transaction.on_commit``.
* Si se agotan los intentos se registra el error completo con un identificador de seguimiento y se lanza
  ``ErrorConcurrencia`` (un ``ValidationError``) para que la vista muestre un mensaje claro, sin HTTP 500
  y sin afirmar que se guardó.
"""
import functools
import logging
import random
import time
import uuid

from django.core.exceptions import ValidationError
from django.db import OperationalError, connection

logger = logging.getLogger(__name__)

CODIGOS_RECUPERABLES = {'40P01', '40001'}
INTENTOS = 3


class ErrorConcurrencia(ValidationError):
    """Otra operación bloqueó los mismos registros; nada se guardó y es seguro reintentar."""

    def __init__(self, seguimiento):
        self.seguimiento = seguimiento
        super().__init__('Otra operación estaba actualizando el mismo expediente y no se pudo completar. '
                         f'No se guardó ningún cambio. Reintente en unos segundos. Código de seguimiento: {seguimiento}.',
                         code='concurrencia')


def es_recuperable(error):
    if not isinstance(error, OperationalError):
        return False
    codigo = getattr(error.__cause__, 'pgcode', None) or getattr(error, 'pgcode', None)
    return codigo in CODIGOS_RECUPERABLES


def reintentar_deadlock(funcion=None, *, intentos=INTENTOS, espera=0.15):
    """Decorador (o ``reintentar_deadlock(f)()``) que repite la operación transaccional completa."""
    def decorar(f):
        @functools.wraps(f)
        def envoltura(*args, **kwargs):
            seguimiento = None
            for intento in range(1, intentos + 1):
                try:
                    return f(*args, **kwargs)
                except OperationalError as error:
                    if not es_recuperable(error) or connection.in_atomic_block:
                        raise
                    seguimiento = seguimiento or uuid.uuid4().hex[:12]
                    logger.warning('Deadlock recuperable en %s (intento %s/%s, seguimiento %s)',
                                   f.__qualname__, intento, intentos, seguimiento, exc_info=True)
                    if intento == intentos:
                        logger.error('Deadlock no resuelto en %s tras %s intentos (seguimiento %s)',
                                     f.__qualname__, intentos, seguimiento, exc_info=True)
                        raise ErrorConcurrencia(seguimiento) from error
                    time.sleep(espera * intento + random.uniform(0, espera))
        return envoltura
    return decorar(funcion) if funcion else decorar


class ConcurrenciaMiddleware:
    """Red de seguridad: un deadlock que llegue hasta la vista no debe terminar en HTTP 500 ni en traza al usuario.

    Registra el error completo con un identificador de seguimiento y devuelve al usuario a la pantalla anterior con un
    mensaje (SweetAlert) que no afirma que se guardó nada. Las vistas que ya gestionan el error conservan sus formularios.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_exception(self, request, exception):
        if isinstance(exception, ErrorConcurrencia):
            seguimiento = exception.seguimiento
            texto = exception.messages[0]
        elif es_recuperable(exception):
            seguimiento = uuid.uuid4().hex[:12]
            logger.error('Deadlock sin gestionar en %s %s (seguimiento %s)', request.method, request.path, seguimiento, exc_info=exception)
            texto = ('Otra operación estaba actualizando los mismos registros y no se pudo completar. No se guardó ningún cambio. '
                     f'Reintente en unos segundos. Código de seguimiento: {seguimiento}.')
        else:
            return None
        from django.contrib import messages
        from django.http import HttpResponseRedirect, JsonResponse
        from django.utils.http import url_has_allowed_host_and_scheme
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or 'application/json' in request.headers.get('accept', ''):
            return JsonResponse({'error': texto, 'seguimiento': seguimiento}, status=409)
        messages.error(request, texto)
        destino = request.META.get('HTTP_REFERER', '')
        if not url_has_allowed_host_and_scheme(destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            destino = request.path
        return HttpResponseRedirect(destino)
