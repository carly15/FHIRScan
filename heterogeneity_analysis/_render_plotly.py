"""Render Jupyter notebooks to HTML with Plotly support."""
import json
import os
import sys
from pathlib import Path


def render(notebook_path, output_path):
    """Render a notebook to HTML using current cell outputs."""
    with open(notebook_path, encoding='utf-8') as f:
        nb = json.load(f)

    _notebook_to_html(nb, output_path)


def execute_and_render(notebook_path, output_path):
    """Execute a notebook and render it to HTML."""
    import subprocess

    with open(notebook_path, encoding='utf-8') as f:
        nb = json.load(f)

    # Try to execute with nbconvert if available
    try:
        result = subprocess.run(
            ['python3', '-m', 'nbconvert', '--to', 'notebook', '--execute', '--inplace', notebook_path],
            capture_output=True, text=True, timeout=600
        )
        if result.returncode == 0:
            with open(notebook_path, encoding='utf-8') as f:
                nb = json.load(f)
        else:
            print(f"Warning: nbconvert failed: {result.stderr[:200]}", file=sys.stderr)
            _execute_notebook(nb)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        print("Warning: nbconvert not available, executing with Python", file=sys.stderr)
        _execute_notebook(nb)

    _notebook_to_html(nb, output_path)


def _execute_notebook(nb):
    """Execute notebook cells using Python exec."""
    import plotly.graph_objects as go
    import plotly.io as pio

    namespace = {
        'go': go,
        'pio': pio,
        'print': print,
        '__name__': '__main__',
    }

    for cell in nb['cells']:
        if cell['cell_type'] == 'code':
            source = ''.join(cell['source'])
            if source.strip():
                try:
                    exec(source, namespace)
                except Exception as e:
                    print(f"Warning: Cell execution failed: {str(e)[:100]}", file=sys.stderr)


def _notebook_to_html(nb, output_path):
    """Convert notebook to HTML with Plotly support."""
    import plotly.graph_objects as go
    import plotly.io as pio

    html_parts = [
        '<!DOCTYPE html>',
        '<html>',
        '<head>',
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        '<title>FHIRScan Report</title>',
        '<script src="https://cdn.plot.ly/plotly-2.26.0.min.js"></script>',
        '<style>',
        'body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 20px 40px; line-height: 1.6; color: #333; }',
        'h1, h2, h3 { color: #222; margin-top: 30px; }',
        'h1 { border-bottom: 2px solid #007bff; padding-bottom: 10px; }',
        '.cell { margin: 20px 0; page-break-inside: avoid; }',
        '.cell-markdown { padding: 10px; border-left: 3px solid #e0e0e0; }',
        '.cell-code { background: #f5f5f5; padding: 10px; border-radius: 4px; overflow-x: auto; }',
        '.cell-code code { font-family: "Courier New", monospace; font-size: 12px; }',
        '.cell-output { margin-top: 10px; }',
        'pre { background: #f0f0f0; padding: 10px; border-radius: 4px; overflow-x: auto; font-size: 12px; }',
        'table { border-collapse: collapse; width: 100%; margin: 10px 0; }',
        'table, th, td { border: 1px solid #ddd; }',
        'th, td { padding: 10px; text-align: left; }',
        'th { background-color: #f9f9f9; font-weight: bold; }',
        'img { max-width: 100%; height: auto; }',
        '.plotly-container { width: 100%; margin: 15px 0; }',
        '.plotly-container div { width: 100% !important; }',
        '@media print { body { margin: 0; } .cell { page-break-inside: avoid; } }',
        '</style>',
        '</head>',
        '<body>',
    ]

    for i, cell in enumerate(nb['cells']):
        cell_type = cell.get('cell_type', '')

        # Skip cells with remove_cell tag
        tags = cell.get('metadata', {}).get('tags', [])
        if 'remove_cell' in tags:
            continue

        if cell_type == 'markdown':
            source = ''.join(cell['source'])
            # Basic markdown to HTML conversion
            source = _markdown_to_html(source)
            html_parts.append(f'<div class="cell cell-markdown">{source}</div>')

        elif cell_type == 'code':
            # Skip code cells for rendered output
            outputs = cell.get('outputs', [])

            if outputs:
                html_parts.append('<div class="cell-output">')

                for output in outputs:
                    output_type = output.get('output_type', '')

                    if output_type == 'display_data' or output_type == 'execute_result':
                        data = output.get('data', {})

                        # Plotly JSON
                        if 'application/vnd.plotly.v1+json' in data:
                            try:
                                plotly_data = data['application/vnd.plotly.v1+json']
                                fig = go.Figure(plotly_data)
                                fig_html = pio.to_html(fig, include_plotlyjs=False, full_html=False)
                                html_parts.append(f'<div class="plotly-container">{fig_html}</div>')
                            except Exception as e:
                                print(f"Warning: Failed to render Plotly: {str(e)[:100]}", file=sys.stderr)

                        # HTML (check first, before text/plain)
                        elif 'text/html' in data:
                            html_content = data['text/html']
                            if isinstance(html_content, list):
                                html_content = ''.join(html_content)
                            html_parts.append(html_content)

                        # Image
                        elif 'image/png' in data:
                            img_data = data['image/png']
                            if isinstance(img_data, list):
                                img_data = ''.join(img_data)
                            html_parts.append(f'<img src="data:image/png;base64,{img_data}" />')

                        elif 'image/jpeg' in data:
                            img_data = data['image/jpeg']
                            if isinstance(img_data, list):
                                img_data = ''.join(img_data)
                            html_parts.append(f'<img src="data:image/jpeg;base64,{img_data}" />')

                        # Plain text
                        elif 'text/plain' in data:
                            text = data['text/plain']
                            if isinstance(text, list):
                                text = ''.join(text)
                            html_parts.append(f'<pre>{_escape_html(text)}</pre>')

                    elif output_type == 'stream':
                        text = output.get('text', [])
                        if isinstance(text, list):
                            text = ''.join(text)

                        # Handle Quarto HTML directives
                        if '`````{=html}' in text:
                            lines = text.split('\n')
                            html_lines = []
                            in_html = False
                            for line in lines:
                                if line.strip() == '`````{=html}':
                                    in_html = True
                                    continue
                                if line.strip() == '`````' and in_html:
                                    break
                                if in_html:
                                    html_lines.append(line)

                            if html_lines:
                                html_content = '\n'.join(html_lines).strip()
                                html_parts.append(html_content)
                            else:
                                html_parts.append(f'<pre>{_escape_html(text)}</pre>')
                        else:
                            html_parts.append(f'<pre>{_escape_html(text)}</pre>')

                    elif output_type == 'error':
                        error_name = output.get('ename', 'Error')
                        error_value = output.get('evalue', '')
                        traceback = output.get('traceback', [])
                        tb_text = '\n'.join(traceback) if traceback else f'{error_name}: {error_value}'
                        html_parts.append(f'<pre style="color: red;">{_escape_html(tb_text)}</pre>')

                html_parts.append('</div>')

    html_parts.extend([
        '</body>',
        '</html>',
    ])

    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)

    with open(output_file, 'w', encoding='utf-8') as f:
        f.write('\n'.join(html_parts))


def _markdown_to_html(markdown_text):
    """Simple markdown to HTML conversion."""
    import re

    html = _escape_html(markdown_text)

    # Headers
    html = re.sub(r'^### (.*?)$', r'<h3>\1</h3>', html, flags=re.MULTILINE)
    html = re.sub(r'^## (.*?)$', r'<h2>\1</h2>', html, flags=re.MULTILINE)
    html = re.sub(r'^# (.*?)$', r'<h1>\1</h1>', html, flags=re.MULTILINE)

    # Bold
    html = re.sub(r'\*\*(.*?)\*\*', r'<strong>\1</strong>', html)
    html = re.sub(r'__(.*?)__', r'<strong>\1</strong>', html)

    # Italic (be careful not to match underscores in code/filenames)
    html = re.sub(r'\*([^\*]+?)\*', r'<em>\1</em>', html)

    # Preserve line breaks but only as simple <br>
    lines = html.split('\n')
    html = '<br>'.join(lines)

    return html


def _escape_html(text):
    """Escape HTML special characters."""
    if not isinstance(text, str):
        text = str(text)
    return (text
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;')
            .replace("'", '&#39;'))
