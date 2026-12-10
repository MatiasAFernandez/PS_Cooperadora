const medioArrastreAdjuntos = window.matchMedia('(min-width: 960px) and (pointer: fine)');

document.querySelectorAll('form[enctype="multipart/form-data"] input[type="file"]').forEach((campo) => {
    if (campo.closest('.rp-dropzone, .sd-dropzone, [data-aporte-drop], [data-file-drop-custom], .file-drop')) {
        return;
    }
    const zona = document.createElement('div');
    zona.className = 'file-drop';

    const ayuda = document.createElement('small');
    ayuda.id = `${campo.id || campo.name}-arrastre`;
    const textoArrastre = campo.multiple ? 'También podés arrastrar archivos aquí.' : 'También podés arrastrar un archivo aquí.';
    const textoSelector = campo.multiple ? 'Elegí los archivos desde tu dispositivo.' : 'Elegí el archivo desde tu dispositivo.';
    const actualizarInstruccion = () => {
        ayuda.textContent = medioArrastreAdjuntos.matches ? textoArrastre : textoSelector;
    };
    actualizarInstruccion();
    medioArrastreAdjuntos.addEventListener('change', () => {
        if (ayuda.textContent === textoArrastre || ayuda.textContent === textoSelector) {
            actualizarInstruccion();
        }
    });
    ayuda.setAttribute('aria-live', 'polite');
    campo.setAttribute('aria-describedby', [campo.getAttribute('aria-describedby'), ayuda.id].filter(Boolean).join(' '));
    campo.before(zona);
    zona.append(campo, ayuda);

    zona.addEventListener('dragover', (evento) => {
        if (!evento.dataTransfer.types.includes('Files')) return;
        evento.preventDefault();
        evento.dataTransfer.dropEffect = campo.disabled ? 'none' : 'copy';
        zona.classList.toggle('file-drop-active', !campo.disabled);
    });

    zona.addEventListener('dragleave', (evento) => {
        if (!zona.contains(evento.relatedTarget)) zona.classList.remove('file-drop-active');
    });

    campo.addEventListener('change', () => {
        const maxBytes = Number(campo.dataset.maxBytes);
        if (maxBytes > 0 && Array.from(campo.files).some((archivo) => archivo.size > maxBytes)) {
            campo.value = '';
            ayuda.textContent = campo.dataset.errorPeso;
            return;
        }
        actualizarInstruccion();
    });
    zona.addEventListener('drop', (evento) => {
        const archivos = evento.dataTransfer.files;
        zona.classList.remove('file-drop-active');
        if (!evento.dataTransfer.types.includes('Files')) return;
        evento.preventDefault();
        if (campo.disabled || !archivos.length) return;
        if (!campo.multiple && archivos.length > 1) {
            ayuda.textContent = 'Soltá un solo archivo en este campo.';
            return;
        }
        campo.files = archivos;
        campo.dispatchEvent(new Event('change', { bubbles: true }));
    });
});
