"""Permite la baja controlada de un plano de biblioteca sin uso histórico.

Los triggers de borrado siguen bloqueando todo, salvo dentro de la transacción de la baja,
que declara `masiscam.baja_plano = 'on'` (SET LOCAL) tras verificar dependencias en el servicio."""
from django.db import migrations

BAJA = "current_setting('masiscam.baja_plano', true) IS DISTINCT FROM 'on'"
TABLAS = {
    'masiscam_t3_referenciatecnica_delete': '1=1',
    'masiscam_t3_aplicabilidadreferenciaequipo_delete': '1=1',
    'masiscam_t3_partereferenciatecnica_delete': "EXISTS (SELECT 1 FROM masiscam_referenciatecnica WHERE id=OLD.referencia_id AND estado<>'BORRADOR')",
    'masiscam_plano_mapaplano_delete': '1=1',
    'masiscam_plano_posicionplano_delete': '1=1',
}


def _reemplazar(schema_editor, con_baja):
    if schema_editor.connection.vendor != 'postgresql':
        return
    for nombre, condicion in TABLAS.items():
        cond = f'({condicion}) AND {BAJA}' if con_baja else condicion
        mensaje = 'plano: informacion protegida' if nombre.startswith('masiscam_plano_') else 'tecnica: informacion protegida'
        schema_editor.execute(f"""CREATE OR REPLACE FUNCTION {nombre}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN IF ({cond}) THEN RAISE EXCEPTION '{mensaje}' USING ERRCODE='23514'; END IF; RETURN OLD; END $$""")


def install(apps, schema_editor):
    _reemplazar(schema_editor, True)


def uninstall(apps, schema_editor):
    _reemplazar(schema_editor, False)


class Migration(migrations.Migration):
    dependencies = [('masiscam', '0050_tolerancia_calibracion')]
    operations = [migrations.RunPython(install, uninstall)]
